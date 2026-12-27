"""The shared key-value store: expiring counters and optional admission leases.

Render Key Value (Redis protocol) in production, an in-process dictionary when `TREG_KV_URL` is
unset (local development, tests, self-hosters without one). Counters and leases expire; the optional
flow-control reader also reads externally published
snapshots without changing their contents or TTL. Each caller owns its unavailable policy. Socket I/O
uses `_TIMEOUT_S`; optional counters and health probes have their own shorter outer deadline.

Review-invitation budgets fail closed, and so do the comparison ready flags (an unread flag
invites nobody); money admission leases report unavailability explicitly
so the caller can retain PostgreSQL's original correctness path. New tenants add narrow methods,
not a generic get/set surface. Local counters do not pretend to provide distributed leases.
"""
from __future__ import annotations

import asyncio
import logging
import math
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Literal, Protocol

from ..config import get_settings

_TIMEOUT_S = 1.0
# Optional work must not make a response wait for money's longer socket timeout.
_OPTIONAL_TIMEOUT_S = 0.2
# Lease attempts outlast one socket timeout; retries share a fixed per-key budget.
# Renewal also remains bounded by the earliest confirmed lease expiry.
_LEASE_ATTEMPT_TIMEOUT_S = 1.5
_LEASE_RETRY_BUDGET_S = 2.5
_LOCAL_MAX_KEYS = 10_000
_FLOW_CONTROL_MAX_BYTES = 32768
ROUTE_RULES_KEY = "treg:route-rules:v1"
_ROUTE_RULES_MAX_BYTES = 262144
# `take_first`: one use of the first window with room, in order, in one round trip. Each key
# counts like `take` (INCR, the window starting at its first use); a key with limit 0 is skipped.
_TAKE_FIRST = """
for i = 1, #KEYS do
    local limit = tonumber(ARGV[i])
    if limit > 0 then
        local n = redis.call('INCR', KEYS[i])
        redis.call('EXPIRE', KEYS[i], ARGV[#KEYS + 1], 'NX')
        if n <= limit then return i end
    end
end
return 0
"""
# `count_call_events`: add each key's uses and read the totals, in one round trip. The first ARGV[1]
# keys are users; the rest are sessions, which start at ARGV[3] uses when they have no count yet.
_COUNT_CALL_EVENTS = """
local totals = {}
for i = 1, #KEYS do
    local uses = ARGV[4 + i]
    if i <= tonumber(ARGV[1]) then
        totals[i] = redis.call('INCRBY', KEYS[i], uses)
        redis.call('EXPIRE', KEYS[i], ARGV[2], 'NX')
    else
        redis.call('SET', KEYS[i], ARGV[3], 'EX', ARGV[4], 'NX')
        totals[i] = redis.call('INCRBY', KEYS[i], uses)
    end
end
return totals
"""
_READ_ORG_FLOW_CONTROL = """
local kind = redis.call('TYPE', KEYS[1]).ok
if kind == 'none' then return false end
if kind ~= 'string' then return -1 end
-- One byte past the cap, so an oversize value reads as invalid instead of cut short.
return redis.call('GETRANGE', KEYS[1], 0, tonumber(ARGV[1]))
"""
log = logging.getLogger("treg.kv")
_clock = time.monotonic


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


_lease_error_lock = threading.Lock()
_lease_errors: dict[tuple[str, str], dict] = {}
_lease_timings: dict[tuple[str, str], dict] = {}
_LEASE_OUTCOMES = {
    "acquire": {"acquired", "busy", "unavailable", "cancelled"},
    "renew": {"renewed", "lost", "unavailable", "cancelled", "deadline_expired"},
    "release": {"released", "lost", "not_owned", "unavailable", "cancelled"},
}
_LEASE_BUCKETS = (10, 50, 100, 200)

AcquireResult = Literal["acquired", "busy", "unavailable"]
RenewResult = Literal["renewed", "lost", "unavailable", "deadline_expired"]
ReleaseResult = Literal["released", "lost", "not_owned", "unavailable"]


@dataclass(frozen=True)
class RateWindowResult:
    outcome: Literal["admit", "over", "unavailable"]
    retry_after_ms: int = 0


@dataclass(frozen=True)
class OrgAdmissionResult:
    outcome: Literal["acquired", "busy", "rate_limited", "unavailable"]
    retry_after_s: int = 0


class FlowControlReadFailure(Enum):
    INVALID = "invalid"
    UNAVAILABLE = "unavailable"


FlowControlReadResult = str | None | FlowControlReadFailure

_RENEW_LEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""
# SET NX PX unless another owner holds the claim `KEYS[2]`: a waiter with priority claims the
# lease's next turn, and only the claim's owner `ARGV[3]` may then take the lease, under a
# token of its own (`ARGV[1]`) so a late release of one lease cannot delete the next.
_ACQUIRE_LEASE_UNLESS_CLAIMED = """
local claim = redis.call('get', KEYS[2])
if claim and claim ~= ARGV[3] then
    return 0
end
if redis.call('set', KEYS[1], ARGV[1], 'NX', 'PX', ARGV[2]) then
    return 1
end
return 0
"""
_RELEASE_LEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

# One sorted set per org; members are unique request owners, scores are Redis-time deadlines.
# Expiry recovers abandoned slots, not proof that old work stopped. Never renew an expired owner.
_SLOT_CLOCK = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
"""
_SLOT_EXTEND = """
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[1])
local last = redis.call('ZRANGE', KEYS[1], -1, -1, 'WITHSCORES')
redis.call('PEXPIREAT', KEYS[1], math.ceil(tonumber(last[2])))
return 1
"""
_ACQUIRE_SLOT = _SLOT_CLOCK + """
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[3]) then return 0 end
""" + _SLOT_EXTEND
_RENEW_SLOT = _SLOT_CLOCK + """
if not redis.call('ZSCORE', KEYS[1], ARGV[1]) then return 0 end
""" + _SLOT_EXTEND
_RELEASE_SLOT = "return redis.call('ZREM', KEYS[1], ARGV[1])"
_RATE_WINDOW = _SLOT_CLOCK + """
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[3]) then
    local first = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    return {0, math.max(0, math.ceil(tonumber(first[2]) - now))}
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[1])
local last = redis.call('ZRANGE', KEYS[1], -1, -1, 'WITHSCORES')
redis.call('PEXPIREAT', KEYS[1], math.ceil(tonumber(last[2])))
return {1, 0}
"""

# A team's allowance counter: a hash of what is still available and the `epoch` of the database
# hold that backs it. Epochs only grow, and every write checks the one stored: a give-back
# reaches only its own counter, and a writer holding an older epoch never replaces a newer one.
# `until` is the time, in epoch milliseconds, past which takes stop until a later add moves it
# on: what is available is kept, but nothing new is spent from a counter nobody has refreshed.
# The caller sets it from the instant it stamped the hold, so an add that arrives late admits
# takes for less time or none, never for a window the hold's stamp does not cover.
#
# A take that leaves the counter within ARGV[2] ms of `until`, or below ARGV[3], answers the
# epoch negated: the money is taken, and this one caller is asked to refill ahead of the calls
# that would otherwise find the counter lapsed. `asked` keeps it to one caller per ARGV[4] ms,
# so a refill that failed, or one that could not lift a low counter, is not asked for per call.
# A deadline the counter has not asked about yet (`asked_for`) asks at once: each refill opens a
# window that may be shorter than the pause. The take that brings the counter from at or above
# the low mark to below it asks at once as well, however the counter got back above (an add, or
# a call giving its money back): the pause is for a counter that stays low. An add that brought
# money ends the pause too: the refill worked.
#
# Each add also notes what the counter held right after it (`filled`) and when, by the store's
# clock (`filled_at`): what it is down by since, over how long, is how fast the team spends from
# it. A refill sized to that reads it with the counter, in the one script it runs before its
# transaction anyway, and nothing on a call's way reads it. A drain and a take-back remove money
# nobody spent, so they drop the note; so does everything that drops what a counter offers.
_ALLOWANCE_ASK_AGAIN_MS = 2000
# Redis and Valkey: `run_id` is new for every start of the server process, a promoted replica
# has its own, and INFO may be called from a script. A hash names the run that built it.
_ALLOWANCE_RUN = """
local run = string.match(redis.call('INFO', 'server'), 'run_id:(%w+)')
if not run then return redis.error_reply('allowance: the store reports no run_id') end
if redis.call('EXISTS', KEYS[1]) == 1 and redis.call('HGET', KEYS[1], 'run') ~= run then
    if redis.call('HEXISTS', KEYS[1], 'frozen') == 1 then
        redis.call('HDEL', KEYS[1], 'avail', 'epoch', 'until', 'asked', 'asked_for', 'filled',
                   'filled_at')
        redis.call('HSET', KEYS[1], 'run', run)
    else
        redis.call('DEL', KEYS[1])
    end
end
"""
_ALLOWANCE_TAKE = _ALLOWANCE_RUN + """
local avail = tonumber(redis.call('HGET', KEYS[1], 'avail'))
if not avail or avail < tonumber(ARGV[1]) then return 0 end
if (redis.call('HGET', KEYS[1], 'frozen') or '0') ~= (redis.call('HGET', KEYS[1], 'thawed') or '0')
then return 0 end
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local fresh_until = tonumber(redis.call('HGET', KEYS[1], 'until') or '0')
if now > fresh_until then return 0 end
local before = avail
avail = redis.call('HINCRBY', KEYS[1], 'avail', '-' .. ARGV[1])
local epoch = redis.call('HGET', KEYS[1], 'epoch')
local near = now + tonumber(ARGV[2]) > fresh_until
local low = tonumber(ARGV[3])
if near or avail < low then
    local window = string.format('%.0f', fresh_until)
    if now - tonumber(redis.call('HGET', KEYS[1], 'asked') or '0') >= tonumber(ARGV[4])
        or (near and redis.call('HGET', KEYS[1], 'asked_for') ~= window)
        or (before >= low and avail < low) then
        redis.call('HSET', KEYS[1], 'asked', string.format('%.0f', now), 'asked_for', window)
        return '-' .. epoch
    end
end
return epoch
"""
_ALLOWANCE_GIVE_BACK = _ALLOWANCE_RUN + """
if redis.call('HGET', KEYS[1], 'epoch') ~= ARGV[1] then return 0 end
redis.call('HINCRBY', KEYS[1], 'avail', ARGV[2])
return 1
"""
# `frozen` counts the freezes; takes stop while `thawed` differs from it. An add may thaw only
# up to the count its caller read BEFORE its database transaction (ARGV[5]): a freeze that
# landed after that read is one the transaction did not account for, and stays in force. A
# counter rebuilt for a newer epoch keeps the counts of the one it replaces.
#
# The counts of a new hash start at a random number its creator supplies, not at zero, and a
# count thaws only when it lies between the hash's own two counts. The store can lose a hash
# and build it again under the same epoch; a count read from the lost one is a count of another
# hash, and says nothing about what its reader saw of this one. Starting each hash somewhere
# else in a range of 2^52 is what tells them apart, with no clock to run backwards.
_ALLOWANCE_COUNTS = """
local function counts(base)
    if redis.call('HEXISTS', KEYS[1], 'frozen') == 1 then return end
    redis.call('HSET', KEYS[1], 'frozen', base, 'thawed', base, 'run', run)
end
"""
_ALLOWANCE_ADD = _ALLOWANCE_RUN + _ALLOWANCE_COUNTS + """
if ARGV[7] ~= run then return -1 end
local stored = redis.call('HGET', KEYS[1], 'epoch')
if stored and tonumber(stored) > tonumber(ARGV[1]) then return -1 end
counts(ARGV[6])
if stored ~= ARGV[1] then
    local frozen = redis.call('HGET', KEYS[1], 'frozen')
    local thawed = redis.call('HGET', KEYS[1], 'thawed')
    redis.call('DEL', KEYS[1])
    redis.call('HSET', KEYS[1], 'epoch', ARGV[1], 'avail', '0', 'frozen', frozen, 'thawed', thawed,
               'run', run)
end
local avail = redis.call('HINCRBY', KEYS[1], 'avail', ARGV[2])
if tonumber(ARGV[2]) > 0 then redis.call('HDEL', KEYS[1], 'asked') end
if tonumber(ARGV[3]) > tonumber(redis.call('HGET', KEYS[1], 'until') or '0') then
    redis.call('HSET', KEYS[1], 'until', ARGV[3])
end
local t = redis.call('TIME')
redis.call('HSET', KEYS[1], 'filled', string.format('%.0f', avail),
           'filled_at', string.format('%.0f', t[1] * 1000 + math.floor(t[2] / 1000)))
local seen = tonumber(ARGV[5])
if seen > tonumber(redis.call('HGET', KEYS[1], 'thawed'))
    and seen <= tonumber(redis.call('HGET', KEYS[1], 'frozen')) then
    redis.call('HSET', KEYS[1], 'thawed', ARGV[5])
end
redis.call('PEXPIRE', KEYS[1], ARGV[4])
return avail
"""
# Takes what is there when the counter holds less than asked: the caller found the counter
# above its hold.
_ALLOWANCE_TAKE_UP_TO = _ALLOWANCE_RUN + """
if redis.call('HGET', KEYS[1], 'epoch') ~= ARGV[1] then return 0 end
local avail = tonumber(redis.call('HGET', KEYS[1], 'avail') or '0')
local taken = math.min(avail, tonumber(ARGV[2]))
if taken > 0 then
    redis.call('HINCRBY', KEYS[1], 'avail', string.format('%.0f', -taken))
    redis.call('HDEL', KEYS[1], 'filled', 'filled_at')
end
return taken
"""
_ALLOWANCE_STATE = _ALLOWANCE_RUN + """
return {tonumber(redis.call('HGET', KEYS[1], 'avail') or '0'),
        tonumber(redis.call('HGET', KEYS[1], 'frozen') or '0'),
        tonumber(redis.call('HGET', KEYS[1], 'thawed') or '0'),
        tonumber(redis.call('HGET', KEYS[1], 'epoch') or '0'), run}
"""
# Only the counter of the caller's epoch: the figure returned is taken out of that hold, and a
# caller that arrives late must not empty the counter of a later one. The hash stays, emptied,
# so its epoch keeps fencing writers that arrive later. It is frozen
# too: what calls in flight give back afterwards is not offered until a refill has looked at it.
_ALLOWANCE_DROP = _ALLOWANCE_RUN + """
if redis.call('HGET', KEYS[1], 'epoch') ~= ARGV[1] then return 0 end
local avail = redis.call('HGET', KEYS[1], 'avail')
if not avail then return 0 end
redis.call('HSET', KEYS[1], 'avail', '0')
redis.call('HINCRBY', KEYS[1], 'frozen', 1)
redis.call('HDEL', KEYS[1], 'filled', 'filled_at')
return tonumber(avail)
"""
# The state, and with it what the counter is down by since the last add and how many ms ago that
# add was by the store's clock: 0 and 0 when there is no note to read, or no counter on offer.
_ALLOWANCE_STATE_AND_PACE = _ALLOWANCE_RUN + """
local avail = tonumber(redis.call('HGET', KEYS[1], 'avail') or '0')
local filled = redis.call('HGET', KEYS[1], 'filled')
local at = redis.call('HGET', KEYS[1], 'filled_at')
local spent, since = 0, 0
if filled and at and redis.call('HEXISTS', KEYS[1], 'epoch') == 1 then
    local t = redis.call('TIME')
    spent = math.max(0, tonumber(filled) - avail)
    since = math.max(0, t[1] * 1000 + math.floor(t[2] / 1000) - tonumber(at))
end
return {avail, tonumber(redis.call('HGET', KEYS[1], 'frozen') or '0'),
        tonumber(redis.call('HGET', KEYS[1], 'thawed') or '0'),
        tonumber(redis.call('HGET', KEYS[1], 'epoch') or '0'), run, spent, since}
"""
# With no hash yet, the freeze is kept in one that holds only the counts, for ARGV[1]: an add on
# its way from a transaction that did not see this freeze builds the counter on top of it, and
# cannot thaw it.
_ALLOWANCE_FREEZE = _ALLOWANCE_RUN + _ALLOWANCE_COUNTS + """
local fresh = redis.call('EXISTS', KEYS[1]) == 0
counts(ARGV[2])
local frozen = redis.call('HINCRBY', KEYS[1], 'frozen', 1)
if fresh then redis.call('PEXPIRE', KEYS[1], ARGV[1]) end
return frozen
"""
# ARGV[2] is the next epoch, computed by the caller: a script cannot print one exactly.
_ALLOWANCE_RETIRE = _ALLOWANCE_RUN + _ALLOWANCE_COUNTS + """
local stored = redis.call('HGET', KEYS[1], 'epoch')
if stored and tonumber(stored) > tonumber(ARGV[1]) then return 0 end
local avail = 0
if stored == ARGV[1] then avail = tonumber(redis.call('HGET', KEYS[1], 'avail')) or 0 end
counts(ARGV[4])
local frozen = redis.call('HGET', KEYS[1], 'frozen')
local thawed = redis.call('HGET', KEYS[1], 'thawed')
redis.call('DEL', KEYS[1])
redis.call('HSET', KEYS[1], 'epoch', ARGV[2], 'avail', '0', 'frozen', frozen, 'thawed', thawed,
           'run', run)
redis.call('PEXPIRE', KEYS[1], ARGV[3])
return avail
"""

# One persistent bucket identity across published versions. Rate and optional slot admission
# happen together: refusals may refill/update bucket metadata, but spend neither resource.
_ADMIT_ORG = """
local MAX_SAFE = 9007199254740991
local MAX_INT = 2147483647
local function finite(n)
    return n and n == n and n > -math.huge and n < math.huge
end
local function integer(n, low, high)
    return finite(n) and n >= low and n <= high and n == math.floor(n)
end
local function decimal(n)
    -- Redis Lua's implicit conversion rounds a value just below one up to one.
    return string.format('%.17g', n)
end
local ttl_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local rps = tonumber(ARGV[4])
local burst = tonumber(ARGV[5])
if not integer(ttl_ms, 1, MAX_SAFE) or not integer(limit, 0, MAX_INT)
    or not finite(rps) or rps <= 0 or rps > MAX_SAFE
    or not integer(burst, 1, MAX_INT) then
    return {3, 0}
end
local slot_kind = 'none'
if limit > 0 then
    slot_kind = redis.call('TYPE', KEYS[1]).ok
    if slot_kind ~= 'none' and slot_kind ~= 'zset' then return {3, 0} end
end
local rate_kind = redis.call('TYPE', KEYS[2]).ok
if rate_kind ~= 'none' and rate_kind ~= 'hash' then return {3, 0} end
local t = redis.call('TIME')
local now_us = tonumber(t[1]) * 1000000 + tonumber(t[2])
local now_ms = math.floor(now_us / 1000)
if not integer(now_us, 0, MAX_SAFE) or (limit > 0 and now_ms + ttl_ms > MAX_SAFE) then
    return {3, 0}
end
local tokens = burst
local last_us = now_us
if rate_kind == 'hash' then
    if redis.call('HLEN', KEYS[2]) ~= 4 then return {3, 0} end
    local state = redis.call('HMGET', KEYS[2], 'tokens', 'last_us', 'rps', 'burst')
    tokens = tonumber(state[1])
    last_us = tonumber(state[2])
    local prior_rps = tonumber(state[3])
    local prior_burst = tonumber(state[4])
    if not finite(tokens) or not integer(last_us, 0, MAX_SAFE)
        or not finite(prior_rps) or prior_rps <= 0 or prior_rps > MAX_SAFE
        or not integer(prior_burst, 1, MAX_INT) or tokens < 0 or tokens > prior_burst then
        return {3, 0}
    end
    -- Fill under the previous policy before recording the incoming policy. Retaining a
    -- future watermark prevents double refill if the Redis clock has moved backwards.
    local elapsed_s = math.max(0, now_us - last_us) / 1000000
    tokens = math.min(prior_burst, tokens + elapsed_s * prior_rps)
    tokens = math.min(burst, tokens)
    last_us = math.max(last_us, now_us)
end
-- Validate even the slot scores before any mutation. Redis excludes NaN scores, so the
-- two extrema establish that every existing deadline is finite and in the safe range.
if slot_kind == 'zset' then
    local first = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    local last = redis.call('ZRANGE', KEYS[1], -1, -1, 'WITHSCORES')
    if (#first > 0 and not integer(tonumber(first[2]), 0, MAX_SAFE))
        or (#last > 0 and not integer(tonumber(last[2]), 0, MAX_SAFE)) then
        return {3, 0}
    end
end
local outcome = 0
local retry_after = 0
if limit > 0 and redis.call('ZCOUNT', KEYS[1], '(' .. decimal(now_ms), '+inf') >= limit then
    outcome = 1
    retry_after = 1
elseif tokens < 1 then
    outcome = 2
    local wait_s = (last_us - now_us) / 1000000 + (1 - tokens) / rps
    retry_after = MAX_INT
    if finite(wait_s) and wait_s < MAX_INT then
        retry_after = math.max(1, math.ceil(wait_s))
    end
else
    tokens = tokens - 1
end
-- A bucket may disappear only when it would be full. Include the retained future
-- watermark; a clock rollback must not shorten expiry and hand out a fresh burst.
local fill_ms = (last_us - now_us) / 1000 + ((burst - tokens) / rps) * 1000
local expiry_ms = nil
if finite(fill_ms) and fill_ms <= MAX_SAFE then
    expiry_ms = math.max(1, math.ceil(fill_ms))
end
redis.call('HSET', KEYS[2], 'tokens', decimal(tokens), 'last_us', decimal(last_us),
    'rps', decimal(rps), 'burst', decimal(burst))
if expiry_ms then
    redis.call('PEXPIRE', KEYS[2], string.format('%.0f', expiry_ms))
else
    -- Extremely small positive rates can exceed safe integer TTLs. Persistent debt
    -- is conservative; capping the TTL would grant another burst before full refill.
    redis.call('PERSIST', KEYS[2])
end
if outcome == 0 and limit > 0 then
    redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now_ms)
    redis.call('ZADD', KEYS[1], now_ms + ttl_ms, ARGV[1])
    local last = redis.call('ZRANGE', KEYS[1], -1, -1, 'WITHSCORES')
    redis.call('PEXPIREAT', KEYS[1], math.ceil(tonumber(last[2])))
end
return {outcome, retry_after}
"""


class Store(Protocol):
    async def use(self, key: str, ttl_s: int) -> int | None:
        """Count one use of `key` inside a window that starts at its first use and lasts `ttl_s`.
        The uses in the window, this one included; None when the store cannot answer."""

    async def take(self, key: str, limit: int, ttl_s: int) -> bool:
        """`use`, True while the window holds `limit` or fewer uses, False past it OR when the
        store cannot answer: a budget that cannot be checked is spent, never free."""

    async def take_first(self, budgets: list[tuple[str, int]], ttl_s: int) -> int | None:
        """`take` on each `(key, limit)` in order until one has room, as one store operation
        under one timeout: the 0-based index of the budget used, None when every one is spent
        OR the store cannot answer (spent, never free, as for `take`)."""

    async def count_call_events(self, users: dict[str, int], sessions: dict[str, int], *, user_ttl_s: int,
                                session_start: int, session_ttl_s: int) -> dict[str, int] | None:
        """Add each key's uses and return every key's total, as one store operation. A session with
        no count starts at `session_start`. None when the store cannot answer."""

    async def restart_call_events(self, session: str, ttl_s: int) -> None:
        """Set one session's count back to zero for `ttl_s`."""

    async def ping(self) -> bool: ...

    async def read_org_flow_control(self, org_id: int) -> FlowControlReadResult:
        """Bounded JSON or missing (None), distinct from invalid data and transport failure."""

    async def read_route_rules(self) -> FlowControlReadResult:
        """The published route rule set, read like a flow-control snapshot."""

    async def acquire_lease(self, key: str, token: str, ttl_ms: int, *,
                            unless: str | None = None,
                            owner: str | None = None) -> AcquireResult:
        """`unless` names a claim key: while a token other than `owner` (default `token`) holds
        it the lease is `busy` even when free, so the claim's holder takes the next turn."""

    async def renew_lease(self, key: str, token: str, ttl_ms: int, *,
                          deadline: float | None = None) -> RenewResult: ...

    async def release_lease(self, key: str, token: str) -> ReleaseResult: ...

    async def acquire_slot(self, key: str, token: str, ttl_ms: int, limit: int) -> AcquireResult: ...

    async def admit_org(self, org_id: int, token: str, ttl_ms: int, limit: int | None, *,
                        rps: float, burst: int) -> OrgAdmissionResult:
        """Spend one rate token and optional slot together; neither is spent on refusal."""

    async def renew_slot(self, key: str, token: str, ttl_ms: int) -> RenewResult: ...

    async def release_slot(self, key: str, token: str) -> ReleaseResult: ...

    async def rate_window(self, key: str, token: str, ttl_ms: int, limit: int) -> RateWindowResult:
        """Admit one member into a sliding window of `limit`, or say how long until one expires."""

    async def allowance_take(self, org_id: int, amount_micro: int, *, ahead_ms: int = 0,
                             low_micro: int = 0) -> int | None:
        """Take `amount_micro` from a team's allowance counter in one atomic step. The counter's
        epoch when taken; 0 when the counter is absent, holds less, or the store's clock is past
        the latest `until_ms` an add set; None when the store cannot answer. Money is never
        taken on 0 or None.

        The epoch comes back negated when the money was taken and the counter is now within
        `ahead_ms` of its deadline or holds less than `low_micro`: that caller should refill it.
        One caller is asked at a time, and again only after a pause."""

    async def allowance_take_up_to(self, org_id: int, epoch: int, amount_micro: int) -> int | None:
        """Take `amount_micro` from the counter of `epoch`, or all it holds when that is less.
        Returns what was taken (0 for another epoch); None when the store cannot answer."""

    async def allowance_give_back(self, org_id: int, epoch: int, amount_micro: int) -> bool | None:
        """Return part of a take to the counter it came from. False when that counter is gone or
        was rebuilt for another epoch (the money then stays in the database hold); None when the
        store cannot answer."""

    async def allowance_add(self, org_id: int, epoch: int, amount_micro: int, *,
                            until_ms: int, ttl_ms: int, seen_frozen: int,
                            run: str) -> int | Literal["stale"] | None:
        """Add to a team's counter after the same amount was committed to its hold. Takes are
        admitted until `until_ms` (epoch milliseconds; an earlier value than the one stored
        changes nothing), and the counter expires after `ttl_ms`. An amount of 0 only renews
        both. `seen_frozen` is the freeze count the caller read before its database transaction:
        the counter is thawed up to it and no further, so a freeze that landed since stays in
        force; a count that is not one of this counter's own thaws nothing. A counter of an older epoch is replaced, not added to. "stale" when the stored
        epoch is newer: this writer's hold has been closed since, and nothing is added. "stale"
        too when the store is no longer in `run`, the run `allowance_state` reported before the
        caller's transaction: freezes sent since that reading may be gone with the restart.
        Otherwise what is now available; None when the store cannot answer."""

    async def allowance_freeze(self, org_id: int, *, ttl_ms: int = 86_400_000) -> int | None:
        """Stop takes from a team's counter, keeping what it holds, until an add whose caller
        read the freeze count after this call. With no counter yet the freeze is still kept,
        for `ttl_ms`, and the counter an add then builds starts frozen. Returns the new count;
        None when the store cannot answer."""

    async def allowance_state(self, org_id: int) -> tuple[int, int, int, int, str] | None:
        """(available, freezes, freezes thawed, epoch) of a team's counter, zeros when absent,
        and the run of the store's server. A reading, already old when it returns: size a
        refill with it, for the hold of that epoch only, and hand its freeze count and run to
        `allowance_add`; never admit a call on it.
        None when the store cannot answer."""

    async def allowance_state_and_pace(
            self, org_id: int) -> tuple[int, int, int, int, str, int, int] | None:
        """`allowance_state`, read in the same atomic step as what the counter is down by since
        the last add and how many ms ago that was, by the store's clock: what the team spent from
        it net of give-backs, and over how long. Both 0 when the counter offers nothing or a
        drain, a take-back or a restart has dropped the reading. For a refill sized to the
        team's spend, in place of `allowance_state`. None when the store cannot answer."""

    async def allowance_drop(self, org_id: int, epoch: int) -> int | None:
        """Empty a team's counter of this epoch and return what it held (0 when absent or of
        another epoch), in one atomic step, so no take can succeed on money the returned figure
        already counts. The epoch stays, for a hold that stays, and the counter is frozen. None
        when the store cannot answer."""

    async def allowance_retire(self, org_id: int, epoch: int, ttl_ms: int) -> int | None:
        """End the counter of a hold that is being deleted: return what it held and leave the
        next epoch behind for `ttl_ms`, so a late add or give-back for `epoch` is refused. 0 and
        no change when a newer epoch is already stored. None when the store cannot answer."""

    async def note_route_health(self, endpoint_id: str, bucket: int, *, failed: bool, slow: bool,
                                ttl_s: int, team: int | None = None) -> None:
        """Count one routed child's answer in its time bucket. Best-effort: a fault loses it.
        With `team`, a failure is kept under that team instead of in the failed count."""

    async def read_route_health(self, endpoint_ids: list[str], buckets: list[int],
                                shared_by: int = 2) -> dict[str, tuple[int, int, int]] | None:
        """Per endpoint, (calls, failed, slow) summed over `buckets`; None when the store cannot
        answer. Failures kept under a team join the failed count only when at least `shared_by`
        teams have one in `buckets`."""

    async def set_flag(self, key: str, ttl_s: int) -> bool:
        """Set a flag for `ttl_s`; False when the store cannot answer."""

    async def has_flag(self, key: str) -> bool:
        """Whether a flag is set; False when the store cannot answer (an unread flag is unset)."""

    async def clear_flag(self, key: str) -> None:
        """Clear a flag. Best-effort: a fault leaves it to expire."""

    async def set_text(self, key: str, value: str, ttl_s: int) -> bool:
        """Keep a short text value for `ttl_s`; False when the store cannot answer."""

    async def mark_call_in_flight(self, call_ref: str, ttl_ms: int) -> bool:
        """Mark a call as running for `ttl_ms`; False when the store cannot answer."""

    async def renew_call_in_flight(self, call_ref: str, ttl_ms: int) -> bool:
        """Extend a mark that is still there; never sets one that is gone. False when it is gone
        or the store cannot answer."""

    async def clear_call_in_flight(self, call_ref: str) -> None:
        """Remove a call's mark. Best-effort: a fault leaves it to expire."""

    async def call_in_flight(self, call_ref: str) -> bool | None:
        """Whether a call's mark is there; None when the store cannot answer."""

    async def mark_calls_in_flight(self, call_refs: list[str], ttl_ms: int) -> None:
        """`mark_call_in_flight` of each, in one round trip, setting a mark that is gone too (a
        store that restarted lost it). Only for marks whose owner knows its call is still
        running. Best-effort."""

    async def clear_calls_in_flight(self, call_refs: list[str]) -> None:
        """`clear_call_in_flight` of each, in one round trip. Best-effort."""

    async def take_text(self, key: str) -> str | None:
        """Read a text value and remove it in one step, so one reader gets it; None when absent or the
        store cannot answer."""

    async def get_text(self, key: str) -> str | None:
        """The text value, or None when it is missing, expired or the store cannot answer."""

    async def get_texts(self, keys: list[str]) -> list[str | None]:
        """`get_text` of each key, in one round trip; all None when the store cannot answer."""

    async def aclose(self) -> None: ...


class LocalStore:
    """Per-process fallback with the same contract. Bounded so a flood of keys cannot grow it."""

    def __init__(self) -> None:
        self._windows: dict[str, tuple[float, int]] = {}
        self._health: dict[tuple[str, int], tuple[float, list]] = {}
        self._values: dict[str, tuple[float, int]] = {}
        self._texts: dict[str, tuple[float, str]] = {}

    def _live_value(self, key: str) -> int | None:
        expires, value = self._values.get(key, (0.0, 0))
        return value if expires > time.monotonic() else None

    def _put_value(self, key: str, value: int, ttl_s: int) -> None:
        now = time.monotonic()
        if key not in self._values and len(self._values) >= _LOCAL_MAX_KEYS:
            self._values = {k: v for k, v in self._values.items() if v[0] > now}
            if len(self._values) >= _LOCAL_MAX_KEYS:
                self._values.clear()
        self._values[key] = (now + ttl_s, value)

    async def set_flag(self, key: str, ttl_s: int) -> bool:
        self._put_value(key, 1, ttl_s)
        return True

    async def has_flag(self, key: str) -> bool:
        return self._live_value(key) is not None

    async def clear_flag(self, key: str) -> None:
        self._values.pop(key, None)
        self._texts.pop(key, None)

    async def set_text(self, key: str, value: str, ttl_s: int) -> bool:
        now = time.monotonic()
        if key not in self._texts and len(self._texts) >= _LOCAL_MAX_KEYS:
            self._texts = {k: v for k, v in self._texts.items() if v[0] > now}
            if len(self._texts) >= _LOCAL_MAX_KEYS:
                self._texts.clear()
        self._texts[key] = (now + ttl_s, value)
        return True

    async def mark_call_in_flight(self, call_ref: str, ttl_ms: int) -> bool:
        self._put_value(_in_flight_key(call_ref), 1, math.ceil(ttl_ms / 1000))
        return True

    async def renew_call_in_flight(self, call_ref: str, ttl_ms: int) -> bool:
        if self._live_value(_in_flight_key(call_ref)) is None:
            return False
        return await self.mark_call_in_flight(call_ref, ttl_ms)

    async def clear_call_in_flight(self, call_ref: str) -> None:
        self._values.pop(_in_flight_key(call_ref), None)

    async def call_in_flight(self, call_ref: str) -> bool | None:
        return self._live_value(_in_flight_key(call_ref)) is not None

    async def mark_calls_in_flight(self, call_refs: list[str], ttl_ms: int) -> None:
        for call_ref in call_refs:
            await self.mark_call_in_flight(call_ref, ttl_ms)

    async def clear_calls_in_flight(self, call_refs: list[str]) -> None:
        for call_ref in call_refs:
            await self.clear_call_in_flight(call_ref)

    async def take_text(self, key: str) -> str | None:
        value = await self.get_text(key)
        self._texts.pop(key, None)
        return value

    async def get_text(self, key: str) -> str | None:
        expires, value = self._texts.get(key, (0.0, ""))
        return value if expires > time.monotonic() else None

    async def get_texts(self, keys: list[str]) -> list[str | None]:
        return [await self.get_text(key) for key in keys]

    async def use(self, key: str, ttl_s: int) -> int:
        return self._add(key, 1, ttl_s)

    def _add(self, key: str, uses: int, ttl_s: int, *, start: int = 0) -> int:
        now = time.monotonic()
        expires, count = self._windows.get(key, (0.0, 0))
        if expires <= now:
            if len(self._windows) >= _LOCAL_MAX_KEYS:
                self._evict(now)
            expires, count = now + ttl_s, start
        count += uses
        self._windows[key] = (expires, count)
        return count

    async def count_call_events(self, users: dict[str, int], sessions: dict[str, int], *, user_ttl_s: int,
                                session_start: int, session_ttl_s: int) -> dict[str, int]:
        return ({key: self._add(key, uses, user_ttl_s) for key, uses in users.items()}
                | {key: self._add(key, uses, session_ttl_s, start=session_start) for key, uses in sessions.items()})

    async def restart_call_events(self, session: str, ttl_s: int) -> None:
        self._windows.pop(session, None)
        self._add(session, 0, ttl_s)

    async def take(self, key: str, limit: int, ttl_s: int) -> bool:
        return await self.use(key, ttl_s) <= limit

    async def take_first(self, budgets: list[tuple[str, int]], ttl_s: int) -> int | None:
        for i, (key, limit) in enumerate(budgets):
            if limit > 0 and await self.take(key, limit, ttl_s):
                return i
        return None

    def _evict(self, now: float) -> None:
        live = {k: v for k, v in self._windows.items() if v[0] > now}
        if len(live) >= _LOCAL_MAX_KEYS:
            live = dict(sorted(live.items(), key=lambda kv: kv[1][0])[_LOCAL_MAX_KEYS // 2:])
        self._windows = live

    async def ping(self) -> bool:
        return True

    async def read_org_flow_control(self, org_id: int) -> FlowControlReadResult:
        # Local state cannot stand in for published Redis configuration.
        return FlowControlReadFailure.UNAVAILABLE

    async def read_route_rules(self) -> FlowControlReadResult:
        return FlowControlReadFailure.UNAVAILABLE

    async def acquire_lease(self, key: str, token: str, ttl_ms: int, *,
                            unless: str | None = None,
                            owner: str | None = None) -> AcquireResult:
        return "unavailable"  # Local counters cannot promise cross-process exclusion.

    async def renew_lease(self, key: str, token: str, ttl_ms: int, *,
                          deadline: float | None = None) -> RenewResult:
        return "unavailable"

    async def release_lease(self, key: str, token: str) -> ReleaseResult:
        return "unavailable"

    async def aclose(self) -> None:
        self._windows.clear()
        self._health.clear()
        self._values.clear()

    async def note_route_health(self, endpoint_id: str, bucket: int, *, failed: bool, slow: bool,
                                ttl_s: int, team: int | None = None) -> None:
        now = time.monotonic()
        key = (endpoint_id, bucket)
        if key not in self._health and len(self._health) >= _LOCAL_MAX_KEYS:
            self._health = {k: v for k, v in self._health.items() if v[0] > now}
            if len(self._health) >= _LOCAL_MAX_KEYS:
                self._health.clear()
        expires, counts = self._health.get(key, (now + ttl_s, [0, 0, 0, {}]))
        counts[0] += 1
        if failed and team is not None:
            counts[3][team] = counts[3].get(team, 0) + 1
        else:
            counts[1] += int(failed)
        counts[2] += int(slow)
        self._health[key] = (expires, counts)

    async def read_route_health(self, endpoint_ids: list[str], buckets: list[int],
                                shared_by: int = 2) -> dict[str, tuple[int, int, int]] | None:
        now = time.monotonic()
        out = {}
        for endpoint_id in endpoint_ids:
            total, teams = [0, 0, 0], {}
            for bucket in buckets:
                expires, counts = self._health.get((endpoint_id, bucket), (0.0, [0, 0, 0, {}]))
                if expires > now:
                    total = [a + b for a, b in zip(total, counts[:3])]
                    for team, n in counts[3].items():
                        teams[team] = teams.get(team, 0) + n
            out[endpoint_id] = (total[0], total[1] + _shared(teams, shared_by), total[2])
        return out

    async def acquire_slot(self, key: str, token: str, ttl_ms: int, limit: int) -> AcquireResult:
        return "unavailable"

    async def admit_org(self, org_id: int, token: str, ttl_ms: int, limit: int | None, *,
                        rps: float, burst: int) -> OrgAdmissionResult:
        return OrgAdmissionResult("unavailable")

    async def renew_slot(self, key: str, token: str, ttl_ms: int) -> RenewResult:
        return "unavailable"

    async def release_slot(self, key: str, token: str) -> ReleaseResult:
        return "unavailable"

    async def rate_window(self, key: str, token: str, ttl_ms: int, limit: int) -> RateWindowResult:
        return RateWindowResult("unavailable")

    # A per-process counter cannot be the one figure every process spends from.
    async def allowance_take(self, org_id: int, amount_micro: int, *, ahead_ms: int = 0,
                             low_micro: int = 0) -> int | None:
        return None

    async def allowance_take_up_to(self, org_id: int, epoch: int, amount_micro: int) -> int | None:
        return None

    async def allowance_give_back(self, org_id: int, epoch: int, amount_micro: int) -> bool | None:
        return None

    async def allowance_add(self, org_id: int, epoch: int, amount_micro: int, *,
                            until_ms: int, ttl_ms: int, seen_frozen: int,
                            run: str) -> int | Literal["stale"] | None:
        return None

    async def allowance_freeze(self, org_id: int, *, ttl_ms: int = 86_400_000) -> int | None:
        return None

    async def allowance_state(self, org_id: int) -> tuple[int, int, int, int, str] | None:
        return None

    async def allowance_state_and_pace(
            self, org_id: int) -> tuple[int, int, int, int, str, int, int] | None:
        return None

    async def allowance_drop(self, org_id: int, epoch: int) -> int | None:
        return None

    async def allowance_retire(self, org_id: int, epoch: int, ttl_ms: int) -> int | None:
        return None


def _idle_closing_pool(url: str, *, max_connections: int, wait_s: float, idle_close_s: float):
    """A bounded pool that waits for a free connection and closes the ones left idle.

    redis-py's default asyncio pool raises at 100 connections per process and never closes an idle
    one, so a peak's connections stay open until the process exits.
    """
    import redis.asyncio as redis  # server extra; imported here so the light CLI never loads it

    class IdleClosingPool(redis.BlockingConnectionPool):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            self._released_at: dict[object, float] = {}

        async def get_connection(self, *args, **kwargs):
            waited = not self.can_get_connection()
            try:
                connection = await super().get_connection(*args, **kwargs)
            except redis.ConnectionError as exc:
                if waited and isinstance(exc.__cause__, TimeoutError):
                    _note_pool_wait(max_connections, timed_out=True)
                raise
            if waited:
                _note_pool_wait(max_connections, timed_out=False)
            return connection

        async def release(self, connection) -> None:
            self._released_at[connection] = _clock()
            await super().release(connection)
            await self.close_idle()

        async def close_idle(self) -> int:
            # get_available_connection pops from the end, so the front was released longest ago.
            cutoff = _clock() - idle_close_s
            available, stale = self._available_connections, []
            while available and self._released_at.get(available[0], cutoff) <= cutoff:
                connection = available.pop(0)
                self._released_at.pop(connection, None)
                stale.append(connection)
            for connection in stale:
                try:
                    await connection.disconnect(nowait=True)
                except Exception:  # noqa: BLE001 - a socket already gone is the goal
                    pass
            return len(stale)

    from redis.asyncio.connection import parse_url

    # ConnectionPool.from_url lets the URL's query (`?max_connections=`, `?timeout=`) override
    # keyword arguments; these settings win instead.
    return IdleClosingPool(**{
        **parse_url(url), "max_connections": max_connections, "timeout": wait_s,
        "socket_timeout": _TIMEOUT_S, "socket_connect_timeout": _TIMEOUT_S,
        "decode_responses": True,
    })


_POOL_WAIT_LOG_S = 60.0
_pool_waits = {"waited": 0, "timed_out": 0, "since": None}


def _note_pool_wait(max_connections: int, *, timed_out: bool) -> None:
    """Count operations that found the pool full; log the counts at most once a minute."""
    try:
        now = _clock()
        _pool_waits["timed_out" if timed_out else "waited"] += 1
        since = _pool_waits["since"]
        if since is not None and now - since < _POOL_WAIT_LOG_S:
            return
        log.warning("kv pool full: %d operations waited for a connection, %d gave up, in %.0fs "
                    "(at most %d per process)", _pool_waits["waited"] + _pool_waits["timed_out"],
                    _pool_waits["timed_out"], 0 if since is None else now - since, max_connections)
        _pool_waits.update(waited=0, timed_out=0, since=now)
    except Exception:  # noqa: BLE001 - observation must not change store behavior
        pass


class RedisStore:
    def __init__(self, url: str) -> None:
        import redis.asyncio as redis  # server extra; imported here so the light CLI never loads it

        settings = get_settings()
        self._client = redis.Redis.from_pool(_idle_closing_pool(
            url, max_connections=settings.kv_max_connections,
            wait_s=settings.kv_pool_wait_s, idle_close_s=settings.kv_idle_close_s,
        ))

    async def use(self, key: str, ttl_s: int) -> int | None:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                async with self._client.pipeline(transaction=True) as pipe:
                    pipe.incr(key)
                    pipe.expire(key, ttl_s, nx=True)  # the window starts at the first use
                    count, _ = await pipe.execute()
            return int(count)
        except Exception as exc:  # noqa: BLE001 — the caller decides what an unanswered count means
            _note_fault(exc, op="use", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return None

    async def take(self, key: str, limit: int, ttl_s: int) -> bool:
        count = await self.use(key, ttl_s)
        return count is not None and count <= limit

    async def take_first(self, budgets: list[tuple[str, int]], ttl_s: int) -> int | None:
        if not budgets:
            return None
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                used = await self._client.eval(
                    _TAKE_FIRST, len(budgets), *(key for key, _ in budgets),
                    *(max(0, int(limit)) for _, limit in budgets), ttl_s)
            used = int(used)
            return used - 1 if 1 <= used <= len(budgets) else None
        except Exception as exc:  # noqa: BLE001 — a store fault is a spent budget, never a call fault
            _note_fault(exc, op="take_first", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return None

    async def count_call_events(self, users: dict[str, int], sessions: dict[str, int], *, user_ttl_s: int,
                                session_start: int, session_ttl_s: int) -> dict[str, int] | None:
        keys = [*users, *sessions]
        if not keys:
            return {}
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                totals = await self._client.eval(
                    _COUNT_CALL_EVENTS, len(keys), *keys, len(users), user_ttl_s, session_start,
                    session_ttl_s, *users.values(), *sessions.values())
            return dict(zip(keys, map(int, totals), strict=True))
        except Exception as exc:  # noqa: BLE001 - the caller decides what an unanswered count means
            _note_fault(exc, op="count_call_events", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return None

    async def restart_call_events(self, session: str, ttl_s: int) -> None:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                await self._client.set(session, 0, ex=ttl_s)
        except Exception as exc:  # noqa: BLE001 - the session keeps the count it had
            _note_fault(exc, op="restart_call_events", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)

    async def set_flag(self, key: str, ttl_s: int) -> bool:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                await self._client.set(key, "1", ex=ttl_s)
            return True
        except Exception as exc:  # noqa: BLE001
            _note_fault(exc, op="set_flag", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return False

    async def has_flag(self, key: str) -> bool:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                return bool(await self._client.exists(key))
        except Exception as exc:  # noqa: BLE001 - an unread flag invites nobody
            _note_fault(exc, op="has_flag", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return False

    async def clear_flag(self, key: str) -> None:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                await self._client.delete(key)
        except Exception as exc:  # noqa: BLE001 - the flag expires on its own
            _note_fault(exc, op="clear_flag", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)

    async def set_text(self, key: str, value: str, ttl_s: int) -> bool:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                await self._client.set(key, value, ex=ttl_s)
            return True
        except Exception as exc:  # noqa: BLE001
            _note_fault(exc, op="set_text", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return False

    async def mark_call_in_flight(self, call_ref: str, ttl_ms: int) -> bool:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                await self._client.set(_in_flight_key(call_ref), "1", px=ttl_ms)
            return True
        except Exception as exc:  # noqa: BLE001 - unmarked, the call keeps a hold of its own
            _note_fault(exc, op="mark_call_in_flight", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return False

    async def renew_call_in_flight(self, call_ref: str, ttl_ms: int) -> bool:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                return bool(await self._client.set(_in_flight_key(call_ref), "1", px=ttl_ms, xx=True))
        except Exception as exc:  # noqa: BLE001 - the mark expires on its own
            _note_fault(exc, op="renew_call_in_flight", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return False

    async def clear_call_in_flight(self, call_ref: str) -> None:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                await self._client.delete(_in_flight_key(call_ref))
        except Exception as exc:  # noqa: BLE001 - the mark expires on its own
            _note_fault(exc, op="clear_call_in_flight", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)

    async def call_in_flight(self, call_ref: str) -> bool | None:
        started = _clock()
        try:
            async with asyncio.timeout(_TIMEOUT_S):
                return bool(await self._client.exists(_in_flight_key(call_ref)))
        except Exception as exc:  # noqa: BLE001 - the caller decides what an unread mark means
            _note_fault(exc, op="call_in_flight", timeout_s=_TIMEOUT_S, started=started)
            return None

    async def mark_calls_in_flight(self, call_refs: list[str], ttl_ms: int) -> None:
        if not call_refs:
            return
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                async with self._client.pipeline(transaction=False) as pipe:
                    for call_ref in call_refs:
                        pipe.set(_in_flight_key(call_ref), "1", px=ttl_ms)
                    await pipe.execute()
        except Exception as exc:  # noqa: BLE001 - the marks expire on their own
            _note_fault(exc, op="mark_calls_in_flight", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)

    async def clear_calls_in_flight(self, call_refs: list[str]) -> None:
        if not call_refs:
            return
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                await self._client.delete(*(_in_flight_key(call_ref) for call_ref in call_refs))
        except Exception as exc:  # noqa: BLE001 - the marks expire on their own
            _note_fault(exc, op="clear_calls_in_flight", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)

    async def take_text(self, key: str) -> str | None:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                value = await self._client.getdel(key)
        except Exception as exc:  # noqa: BLE001 - an unread value is a missing one
            _note_fault(exc, op="take_text", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return None
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    async def get_text(self, key: str) -> str | None:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                value = await self._client.get(key)
        except Exception as exc:  # noqa: BLE001 - an unread value is a missing one
            _note_fault(exc, op="get_text", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return None
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    async def get_texts(self, keys: list[str]) -> list[str | None]:
        if not keys:
            return []
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                values = await self._client.mget(keys)
        except Exception as exc:  # noqa: BLE001 - unread values are missing ones
            _note_fault(exc, op="get_texts", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return [None] * len(keys)
        return [None if v is None else v.decode() if isinstance(v, bytes) else str(v) for v in values]

    async def read_org_flow_control(self, org_id: int) -> FlowControlReadResult:
        if type(org_id) is not int or not 0 < org_id <= 2147483647:
            return FlowControlReadFailure.INVALID
        return await self._read_published(f"treg:traffic-control:org:{org_id}",
                                          _FLOW_CONTROL_MAX_BYTES)

    async def read_route_rules(self) -> FlowControlReadResult:
        return await self._read_published(ROUTE_RULES_KEY, _ROUTE_RULES_MAX_BYTES)

    async def _read_published(self, key: str, max_bytes: int) -> FlowControlReadResult:
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                value = await self._client.eval(_READ_ORG_FLOW_CONTROL, 1, key, max_bytes)
            if value is None:
                return None
            if not isinstance(value, str) or len(value.encode("utf-8")) > max_bytes:
                return FlowControlReadFailure.INVALID
            return value
        except UnicodeError:
            return FlowControlReadFailure.INVALID
        except Exception:  # noqa: BLE001
            # No URL, raw JSON, or exception text in the admission path.
            return FlowControlReadFailure.UNAVAILABLE

    async def _slot_eval(self, script: str, key: str, *args) -> int | None:
        try:
            # No contention wait or retry queue. Ambiguous writes are cleaned by owner token.
            async with asyncio.timeout(_TIMEOUT_S):
                return int(await self._client.eval(script, 1, key, *args))
        except Exception:  # noqa: BLE001 - any Redis fault reads as unavailable admission
            # No URL, token, request data or exception text in this admission signal.
            return None

    async def acquire_slot(self, key: str, token: str, ttl_ms: int, limit: int) -> AcquireResult:
        result = await self._slot_eval(_ACQUIRE_SLOT, key, token, ttl_ms, limit)
        return "unavailable" if result is None else "acquired" if result else "busy"

    async def admit_org(self, org_id: int, token: str, ttl_ms: int, limit: int | None, *,
                        rps: float, burst: int) -> OrgAdmissionResult:
        if (type(org_id) is not int or not 0 < org_id <= 2147483647
                or not isinstance(token, str) or not token
                or type(ttl_ms) is not int or not 0 < ttl_ms <= 9007199254740991
                or (limit is not None and (type(limit) is not int or not 0 < limit <= 2147483647))
                or type(rps) not in (int, float) or not 0 < rps <= 9007199254740991
                or not math.isfinite(rps)
                or type(burst) is not int or not 0 < burst <= 2147483647):
            return OrgAdmissionResult("unavailable")
        try:
            # No retry: a lost reply may already have spent the rate token. Owner-token
            # slot cleanup belongs to the caller and never refunds rate consumption.
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                result = await self._client.eval(
                    _ADMIT_ORG, 2, f"treg:org-concurrency:v1:{org_id}",
                    f"treg:org-rate:v1:{org_id}", token, ttl_ms,
                    limit if limit is not None else 0, format(rps, ".17g"), burst)
            if (not isinstance(result, (list, tuple)) or len(result) != 2
                    or type(result[0]) is not int or result[0] not in (0, 1, 2, 3)
                    or type(result[1]) is not int or not 0 <= result[1] <= 2147483647):
                return OrgAdmissionResult("unavailable")
            outcomes = ("acquired", "busy", "rate_limited", "unavailable")
            return OrgAdmissionResult(outcomes[result[0]], result[1])
        except Exception:  # noqa: BLE001 - any Redis fault reads as unavailable admission
            # Cancellation propagates; logs never receive Redis URLs or exception data.
            return OrgAdmissionResult("unavailable")

    async def renew_slot(self, key: str, token: str, ttl_ms: int) -> RenewResult:
        result = await self._slot_eval(_RENEW_SLOT, key, token, ttl_ms)
        return "unavailable" if result is None else "renewed" if result else "lost"

    async def release_slot(self, key: str, token: str) -> ReleaseResult:
        result = await self._slot_eval(_RELEASE_SLOT, key, token)
        return "unavailable" if result is None else "released" if result else "not_owned"

    async def rate_window(self, key: str, token: str, ttl_ms: int, limit: int) -> RateWindowResult:
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                result = await self._client.eval(_RATE_WINDOW, 1, key, token, ttl_ms, limit)
            admitted, wait_ms = int(result[0]), int(result[1])
        except Exception:  # noqa: BLE001 - any Redis fault reads as an unknown window
            return RateWindowResult("unavailable")
        return RateWindowResult("admit") if admitted else RateWindowResult("over", wait_ms)

    async def _allowance_eval(self, script: str, org_id: int, *args: int,
                              run: str | None = None) -> int | None:
        if any(type(value) is not int or value < 0 for value in (org_id, *args)):
            raise ValueError("allowance counter arguments are non-negative integers")
        if run is not None:
            if type(run) is not str or not run.isalnum():
                raise ValueError("a store run is the identifier `allowance_state` reported")
            args = (*args, run)
        started = _clock()
        try:
            async with asyncio.timeout(_TIMEOUT_S):
                return int(await self._client.eval(script, 1, _allowance_key(org_id), *args))
        except Exception as exc:  # noqa: BLE001 - the caller falls back to the database path
            _note_fault(exc, op="_allowance_eval", timeout_s=_TIMEOUT_S, started=started)
            return None

    async def allowance_take(self, org_id: int, amount_micro: int, *, ahead_ms: int = 0,
                             low_micro: int = 0) -> int | None:
        if amount_micro == 0:
            raise ValueError("an allowance take is a positive amount")
        return await self._allowance_eval(
            _ALLOWANCE_TAKE, org_id, amount_micro, ahead_ms, low_micro, _ALLOWANCE_ASK_AGAIN_MS)

    async def allowance_take_up_to(self, org_id: int, epoch: int, amount_micro: int) -> int | None:
        return await self._allowance_eval(_ALLOWANCE_TAKE_UP_TO, org_id, epoch, amount_micro)

    async def allowance_give_back(self, org_id: int, epoch: int, amount_micro: int) -> bool | None:
        result = await self._allowance_eval(_ALLOWANCE_GIVE_BACK, org_id, epoch, amount_micro)
        return None if result is None else bool(result)

    async def allowance_add(self, org_id: int, epoch: int, amount_micro: int, *,
                            until_ms: int, ttl_ms: int, seen_frozen: int,
                            run: str) -> int | Literal["stale"] | None:
        result = await self._allowance_eval(
            _ALLOWANCE_ADD, org_id, epoch, amount_micro, until_ms, ttl_ms, seen_frozen,
            _new_counts(), run=run)
        return "stale" if result == -1 else result

    async def allowance_freeze(self, org_id: int, *, ttl_ms: int = 86_400_000) -> int | None:
        return await self._allowance_eval(_ALLOWANCE_FREEZE, org_id, ttl_ms, _new_counts())

    async def allowance_state(self, org_id: int) -> tuple[int, int, int, int, str] | None:
        started = _clock()
        try:
            async with asyncio.timeout(_TIMEOUT_S):
                avail, frozen, thawed, epoch, run = await self._client.eval(
                    _ALLOWANCE_STATE, 1, _allowance_key(org_id))
            return (int(avail), int(frozen), int(thawed), int(epoch),
                    run.decode() if isinstance(run, bytes) else str(run))
        except Exception as exc:  # noqa: BLE001 - the caller falls back to the database path
            _note_fault(exc, op="allowance_state", timeout_s=_TIMEOUT_S, started=started)
            return None

    async def allowance_state_and_pace(
            self, org_id: int) -> tuple[int, int, int, int, str, int, int] | None:
        started = _clock()
        try:
            async with asyncio.timeout(_TIMEOUT_S):
                avail, frozen, thawed, epoch, run, spent, since_ms = await self._client.eval(
                    _ALLOWANCE_STATE_AND_PACE, 1, _allowance_key(org_id))
            return (int(avail), int(frozen), int(thawed), int(epoch),
                    run.decode() if isinstance(run, bytes) else str(run), int(spent),
                    int(since_ms))
        except Exception as exc:  # noqa: BLE001 - the caller falls back to the database path
            _note_fault(exc, op="allowance_state_and_pace", timeout_s=_TIMEOUT_S, started=started)
            return None

    async def allowance_drop(self, org_id: int, epoch: int) -> int | None:
        return await self._allowance_eval(_ALLOWANCE_DROP, org_id, epoch)

    async def allowance_retire(self, org_id: int, epoch: int, ttl_ms: int) -> int | None:
        return await self._allowance_eval(
            _ALLOWANCE_RETIRE, org_id, epoch, epoch + 1, ttl_ms, _new_counts())

    async def note_route_health(self, endpoint_id: str, bucket: int, *, failed: bool, slow: bool,
                                ttl_s: int, team: int | None = None) -> None:
        key = _route_health_key(endpoint_id, bucket)
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                async with self._client.pipeline(transaction=False) as pipe:
                    pipe.hincrby(key, "n", 1)
                    if failed:
                        pipe.hincrby(key, "f" if team is None else f"{_TEAM_FIELD}{team}", 1)
                    if slow:
                        pipe.hincrby(key, "s", 1)
                    pipe.expire(key, ttl_s, nx=True)
                    await pipe.execute()
        except Exception:  # noqa: BLE001 - health is advisory; a lost count only delays a verdict
            return

    async def read_route_health(self, endpoint_ids: list[str], buckets: list[int],
                                shared_by: int = 2) -> dict[str, tuple[int, int, int]] | None:
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                async with self._client.pipeline(transaction=False) as pipe:
                    for endpoint_id in endpoint_ids:
                        for bucket in buckets:
                            pipe.hgetall(_route_health_key(endpoint_id, bucket))
                    rows = await pipe.execute()
        except Exception:  # noqa: BLE001 - an unreadable store reads as no evidence
            return None
        out = {}
        for i, endpoint_id in enumerate(endpoint_ids):
            total, teams = {"n": 0, "f": 0, "s": 0}, {}
            for row in rows[i * len(buckets):(i + 1) * len(buckets)]:
                for field, value in (row or {}).items():
                    field = field.decode() if isinstance(field, bytes) else str(field)
                    try:
                        count = max(0, int(value or 0))
                    except (TypeError, ValueError):
                        continue
                    if field in total:
                        total[field] += count
                    elif field.startswith(_TEAM_FIELD):
                        teams[field] = teams.get(field, 0) + count
            out[endpoint_id] = (total["n"], total["f"] + _shared(teams, shared_by), total["s"])
        return out

    async def ping(self) -> bool:
        started = _clock()
        try:
            async with asyncio.timeout(_OPTIONAL_TIMEOUT_S):
                return bool(await self._client.ping())
        except Exception as exc:  # noqa: BLE001
            _note_fault(exc, op="ping", timeout_s=_OPTIONAL_TIMEOUT_S, started=started)
            return False

    async def acquire_lease(self, key: str, token: str, ttl_ms: int, *,
                            unless: str | None = None,
                            owner: str | None = None) -> AcquireResult:
        """A short-lived admission lease, never the authority for a money write.

        Unavailable is deliberately distinct from contention. Lease callers aggregate faults;
        unlike optional invitation budgets, an outage must not discard a pending settlement.
        With `unless`, the lease is busy while a token other than `owner` (default `token`)
        holds that claim key (one script, so a claim set between the check and the SET cannot
        be missed).
        """
        started = _clock()
        outcome = "cancelled"
        try:
            async with asyncio.timeout(_LEASE_ATTEMPT_TIMEOUT_S):
                if unless is None:
                    acquired = await self._client.set(key, token, nx=True, px=ttl_ms)
                else:
                    acquired = await self._client.eval(
                        _ACQUIRE_LEASE_UNLESS_CLAIMED, 2, key, unless, token, ttl_ms,
                        owner or token)
            outcome = "acquired" if acquired else "busy"
            return outcome
        except Exception as exc:  # noqa: BLE001 - cancellation still propagates to the owning scope
            outcome = "unavailable"
            _record_lease_error("acquire", exc, started)
            return "unavailable"
        finally:
            _record_lease_timing("acquire", outcome, started)

    async def renew_lease(self, key: str, token: str, ttl_ms: int, *,
                          deadline: float | None = None) -> RenewResult:
        """Retry one transient fault with the original token; never recreate an expired lease.

        The gate supplies the earliest held lease's absolute time.monotonic() deadline.
        Check it before each EVAL: a cooperative timeout may arrive late or be translated
        into a transient error by driver cleanup. These budgets cannot preempt a pause.
        A lost reply may have extended the TTL, but only a confirmed renewal retains ownership.
        """
        stop_at = time.monotonic() + _LEASE_RETRY_BUDGET_S
        if deadline is not None:
            stop_at = min(stop_at, deadline)
        for attempt in range(2):
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                return "deadline_expired"
            remaining = stop_at - now
            if remaining <= 0:
                break
            started = _clock()
            outcome = "cancelled"
            validity_limited = stop_at == deadline and remaining <= _LEASE_ATTEMPT_TIMEOUT_S
            attempt_timeout = asyncio.timeout(min(remaining, _LEASE_ATTEMPT_TIMEOUT_S))
            try:
                async with attempt_timeout:
                    renewed = await self._client.eval(_RENEW_LEASE, 1, key, token, ttl_ms)
                outcome = "renewed" if renewed else "lost"
                return outcome
            except Exception as exc:  # noqa: BLE001 - cancellation and ownership loss never retry
                if isinstance(exc, TimeoutError) and attempt_timeout.expired() and validity_limited:
                    outcome = "deadline_expired"
                    return "deadline_expired"
                outcome = "unavailable"
                _record_lease_error("renew", exc, started)
                if deadline is not None and time.monotonic() >= deadline:
                    return "deadline_expired"  # Retain the actual failed attempt above.
                if attempt or not _transient_lease_error(exc):
                    return "unavailable"
            finally:
                _record_lease_timing("renew", outcome, started, retry=bool(attempt))
        return "unavailable"

    async def release_lease(self, key: str, token: str) -> ReleaseResult:
        """Retry one ambiguous transient failure with the same owner-checked delete.

        A retry that finds no matching owner cannot distinguish a lost reply after DEL from an
        expired/replaced lease. It is safe cleanup, but not evidence that this owner lost its
        lease while working. No retry may delete a later owner's token.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _LEASE_RETRY_BUDGET_S
        for attempt in range(2):
            if loop.time() >= deadline:
                break
            started = _clock()
            outcome = "cancelled"
            try:
                async with asyncio.timeout_at(min(deadline, loop.time() + _LEASE_ATTEMPT_TIMEOUT_S)):
                    released = await self._client.eval(_RELEASE_LEASE, 1, key, token)
                outcome = "released" if released else ("not_owned" if attempt else "lost")
                return outcome
            except Exception as exc:  # noqa: BLE001 - cancellation never retries
                outcome = "unavailable"
                _record_lease_error("release", exc, started)
                if attempt or not _transient_lease_error(exc):
                    return "unavailable"
            finally:
                _record_lease_timing("release", outcome, started, retry=bool(attempt))
        return "unavailable"

    async def aclose(self) -> None:
        try:
            await self._client.aclose()
        except Exception:  # noqa: BLE001
            pass


def _transient_lease_error(exc: Exception) -> bool:
    from redis import exceptions as errors

    # Authentication errors inherit ConnectionError, but retrying them cannot recover a lease.
    if isinstance(exc, (errors.AuthenticationError, errors.AuthorizationError, errors.NoPermissionError)):
        return False
    return isinstance(exc, (TimeoutError, errors.TimeoutError, errors.ConnectionError))


def _record_lease_timing(phase: str, outcome: str, started: float, *, retry: bool = False) -> None:
    """Fixed-cardinality command-attempt summaries; no IDs, I/O or per-command events."""
    try:
        if outcome not in _LEASE_OUTCOMES.get(phase, ()):
            return
        elapsed_ms = max(0.0, _clock() - started) * 1000
        bucket = next((f"bucket_le_{limit}_ms" for limit in _LEASE_BUCKETS if elapsed_ms <= limit),
                      "bucket_gt_200_ms")
        with _lease_error_lock:
            row = _lease_timings.setdefault((phase, outcome), {
                "event": "kv_lease_gauge", "phase": phase, "outcome": outcome,
                "count": 0, "retry_count": 0, "elapsed_total_ms": 0.0, "elapsed_max_ms": 0.0,
                **{f"bucket_le_{limit}_ms": 0 for limit in _LEASE_BUCKETS}, "bucket_gt_200_ms": 0,
            })
            row["count"] += 1
            row["retry_count"] += int(retry)
            row["elapsed_total_ms"] += elapsed_ms
            row["elapsed_max_ms"] = max(row["elapsed_max_ms"], elapsed_ms)
            row[bucket] += 1
    except Exception:  # noqa: BLE001 - observation must not change money admission behavior
        pass


def drain_lease_timings() -> list[dict]:
    """Disjoint duration buckets per attempt; only the existing background runner drains them."""
    with _lease_error_lock:
        rows = list(_lease_timings.values())
        _lease_timings.clear()
    return rows


def _record_lease_error(phase: str, exc: Exception, started: float) -> None:
    """Only bounded memory work on the caller; never retain an exception or its message."""
    try:
        from redis import exceptions as errors

        if phase not in {"acquire", "renew", "release"}:
            return
        if isinstance(exc, TimeoutError):
            error_type = "deadline_exceeded"
        elif isinstance(exc, errors.TimeoutError):
            error_type = "redis_timeout"
        elif isinstance(exc, errors.AuthenticationError):
            error_type = "authentication"
        elif isinstance(exc, (errors.NoPermissionError, errors.AuthorizationError)):
            error_type = "permission"
        elif isinstance(exc, errors.ConnectionError):
            error_type = "connection"
        elif isinstance(exc, errors.ResponseError):
            error_type = "response"
        else:
            error_type = "other"
        elapsed_ms = round(max(0.0, _clock() - started) * 1000, 3)
        failed_at = _utcnow()
        with _lease_error_lock:
            # Three phases times seven fixed types; unknown exception classes share "other".
            row = _lease_errors.setdefault((phase, error_type), {
                "event": "kv_lease_error", "phase": phase, "error_type": error_type,
                "count": 0, "first_failed_at": failed_at, "last_failed_at": failed_at,
                "elapsed_max_ms": 0.0, "socket_timeout_ms": _TIMEOUT_S * 1000,
                "operation_deadline_ms": _LEASE_ATTEMPT_TIMEOUT_S * 1000,
            })
            row["count"] += 1
            row["last_failed_at"] = failed_at
            row["elapsed_max_ms"] = max(row["elapsed_max_ms"], elapsed_ms)
    except Exception:  # noqa: BLE001 - diagnostics cannot alter lease/fallback behavior
        pass


def drain_lease_errors() -> list[dict]:
    """Minute/worker-exit summaries for the existing background diagnostic log sink."""
    with _lease_error_lock:
        rows = list(_lease_errors.values())
        _lease_errors.clear()
    return rows


def _new_counts() -> int:
    """Where the freeze counts of a new allowance hash start: below 2^52, so the store's
    numbers stay exact however many freezes follow."""
    return 2**40 + secrets.randbelow(2**52 - 2**40)


def _allowance_key(org_id: int) -> str:
    return f"treg:money-allowance:v1:{org_id}"


_TEAM_FIELD = "t:"


def _shared(teams: dict, shared_by: int) -> int:
    """Failures kept per team, counted only when at least `shared_by` teams have one."""
    return sum(teams.values()) if len(teams) >= max(1, shared_by) else 0


def _route_health_key(endpoint_id: str, bucket: int) -> str:
    return f"treg:route-health:v1:{endpoint_id}:{bucket}"


def _note_fault(exc: BaseException, *, op: str, timeout_s: float, started: float) -> None:
    elapsed_ms = (_clock() - started) * 1000
    # Redis errors can echo the command and its arguments.
    value = f"op={op} timeout_s={timeout_s} elapsed_ms={elapsed_ms:.3f}"
    log.warning("kv unavailable: %s: %s", type(exc).__name__, value)

    from .. import analytics  # lazy: analytics imports config, and this module is imported early

    analytics.capture_fault(exc, component="kv", logger=f"kv.{op}", value=value)


def _in_flight_key(call_ref: str) -> str:
    return f"treg:call-in-flight:v1:{call_ref}"


_store: Store | None = None


def store() -> Store:
    """The process-wide store, built on first use from `TREG_KV_URL`."""
    global _store
    if _store is None:
        url = get_settings().kv_url
        _store = RedisStore(url) if url else LocalStore()
    return _store


def configured() -> bool:
    return bool(get_settings().kv_url)


async def close() -> None:
    global _store
    if _store is not None:
        await _store.aclose()
        _store = None
