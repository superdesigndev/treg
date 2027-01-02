"""What the calls we have already served say about each catalog endpoint.

The catalog's own numbers are *claims*: a price read off a rate card, a `verified:` stamp from the
day someone ran it. This module answers the other question — **does it still work, how fast, and
does it charge what it said?** — from `CallRecord`, which has recorded `endpoint_id`, `status_code`,
`duration_ms` and `cost_observed_micro` since the marketplace shipped. Nothing new is collected here;
it was always being written and never read.

This is the half of "compare providers" that only treg can do. Anyone can read a rate card; only the
party that sees every call, across every tenant, can say which of nine email-lookup providers
answered 400 times without failing. It is what makes an agent's choice factual instead of a guess.

**Aggregate only, and never below a floor.** Rows are pooled across every org, so the output must
carry nothing that could identify a caller: counts, rates and percentiles only — never who, never
when-exactly, never a params_hash. And an endpoint with fewer than `MIN_SAMPLES` calls reports
`samples` and nothing else: with two calls behind it, a "100% success" number is noise dressed as
evidence, and on a quiet endpoint it could also be one org's activity made visible.

This remains the authoritative read-only calculation. Catalog views reach it through the
`EndpointObservationReader` port; the hosted adapter keeps a bounded-staleness process cache so a
search burst cannot multiply this query by request concurrency. Percentiles are computed in Python
because `percentile_cont` is not portable to SQLite (the same tradeoff `reconcile.py` documents for
its JSON provenance).
"""

from __future__ import annotations

import math
import random
from bisect import bisect_right
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import accumulate
from typing import Protocol, TypeAlias

from sqlalchemy import case, false, func, not_, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...models import CallRecord

WINDOW_DAYS = 30
MIN_SAMPLES = 5          # below this we publish the count and nothing else (see module docstring)
_MAX_ROWS = 20_000       # bound the latency fetch; percentiles do not get truer past this
# Successful durations kept per endpoint per day in the folded read model (`EndpointDayStat`).
# Thirty days of these is 12,000 values, the same order as `_MAX_ROWS`; past that a percentile
# does not get truer, it only gets dearer to store and read.
LATENCY_SAMPLE = 400

EndpointObservation: TypeAlias = dict[str, int | float | None]
ObservationSnapshot: TypeAlias = dict[str, EndpointObservation]
RoutedCost: TypeAlias = dict[str, int | str | None]
RoutedCostSnapshot: TypeAlias = dict[str, RoutedCost]

REFUSAL_HOUR_CAP = 20      # refusals counted per team, endpoint and hour, so one burst stays small
MIN_REFUSED_TEAMS = 3      # teams refused on a day before that day counts at all
REFUSAL_WINDOW_DAYS = 7    # shorter than `WINDOW_DAYS`, so an endpoint recovers soon after they stop
MIN_REFUSALS = 20          # counted refusals in the window below which they change nothing

COST_WINDOWS = (7, 30)   # days: the recent window, then the longer one when it is too thin
MIN_COST_TEAMS = 5       # distinct teams behind a published routed cost, so none is ever one team's
MIN_SPREAD_TEAMS = 10    # teams with a successful call behind a published median and p90 across teams


def decided(status_code: int, hit: bool | None, outcome: str | None,
            empty_fails: bool) -> tuple[bool, bool]:
    """(success, failure) of one row the endpoint answered; neither = not decided.

    A row carrying `outcome` (the row's own declaration, `results.judged_outcome`) is judged by
    it whatever its status: `hit` succeeds, `miss` fails only where the capability counts an empty
    answer as a failure (`empty_fails`, the contract's `empty_is_failure`), and `not_found` (the
    target itself does not exist) decides nothing. An error a row declares inside a 2xx mixes the
    caller's mistakes (a field the provider refused) with the provider's own failures, so it is
    treated as a 4xx is, never a success and never held against the provider, except where the
    status rule already fails it: an error that found nothing (`hit` False) under `empty_fails`.
    `failed` (the provider's declared own-failure answer, or treg's own key refused) fails whatever
    its status. Any other row keeps the status rule: 2xx succeeds unless an `empty_fails` adapter judged it empty, 5xx and 405 fail, and the
    rest of 4xx is the caller's. `observed` spells the same rule in SQL."""
    if outcome is not None:
        if outcome == "failed":
            return (False, True)
        if outcome == "miss":
            return (not empty_fails, empty_fails)
        if outcome == "error":
            return (False, empty_fails and hit is False)
        return (outcome == "hit", False)
    empty = empty_fails and status_code < 300 and hit is False
    return (status_code < 300 and not empty,
            empty or status_code >= 500 or status_code == 405)


def is_fallback(call_ref: str | None, routed_fallback: bool | None = None) -> bool:
    """Whether a CallRecord row is a router fallback attempt rather than a first-choice call.

    Uses `CallRecord.routed_fallback` when recorded; rows without it infer fallback from
    `call_ref` ending in `:r<n>` with `n >= 1` (`:r0`, direct calls, `:v`, `:s<n>` and `:p<k>`
    polls are first-choice).
    """
    if routed_fallback is not None:
        return routed_fallback
    parent, sep, tail = (call_ref or "").rpartition(":r")
    return sep == ":r" and bool(parent) and tail.isdigit() and int(tail) > 0


def refused_by_provider(*, status_code: int, credential_tier: str | None, refused_by: str | None,
                        outcome: str | None, kind: str) -> bool:
    """Whether a row is the provider's rate limit on treg's shared key. A 429 on a team's own key is
    that team's account, one treg answered itself never reached the provider, one with an `outcome`
    is already judged by it, and a task poll is no new question."""
    return (status_code == 429 and credential_tier == "platform" and refused_by is None
            and outcome is None and kind != "async_poll")


@dataclass(frozen=True)
class RefusalDay:
    """One endpoint's decided calls and counted refusals on one UTC day (`EndpointDayStat`)."""

    day: str
    ok: int
    bad: int
    limited: int        # at most `REFUSAL_HOUR_CAP` per team and hour
    limited_teams: int


def refusals(days: Iterable[RefusalDay], *, now: datetime | None = None) -> tuple[int, float]:
    """The refusals of the recent window that count, and their share of its decided calls and them."""
    first = window_days(now, days=REFUSAL_WINDOW_DAYS)
    recent = [d for d in days if d.day >= first]
    counted = sum(d.limited for d in recent if d.limited_teams >= MIN_REFUSED_TEAMS)
    if counted < MIN_REFUSALS:
        return counted, 0.0
    return counted, counted / (sum(d.ok + d.bad for d in recent) + counted)


def with_refusals(observed: EndpointObservation, share: float) -> EndpointObservation:
    """`observed` with refusals counted as failed calls. Not published: `catalog refusals` compares it."""
    rate = observed["ok_rate"]
    return observed if rate is None or not share else {**observed, "ok_rate": round(rate * (1 - share), 4)}


def found(hit: bool | None, outcome: str | None, hit_from: str) -> bool | None:
    """Whether one answered row found something, for the hit rate; None = not decided. `hit_from`
    is the endpoint's `results.hit_source`. Under `outcome` a miss recorded without one is left out
    too, because the finds beside it were never recorded. `observed` spells the same rule in SQL."""
    if hit_from == "adapter":
        return hit
    return {"hit": True, "miss": False}.get(outcome) if hit_from == "outcome" else None


@dataclass
class Tally:
    """The evidence about one endpoint, before any judgement is applied to it.

    One `Tally` is one UTC day of one endpoint in the folded read model, or the whole window when
    the days are merged, or the whole window straight from `callrecord` in `observed()`. All three
    reach the same numbers through `publish`, so the rules about what counts (a 4xx is the
    caller's fault, a 405 is the catalog's, a refusal is nobody's evidence) live in exactly one
    place each: the SQL in `observed` and the Python in `fold`, and the tests hold them equal.
    """

    n: int = 0
    ok: int = 0
    bad: int = 0
    fallback_ok: int = 0
    fallback_bad: int = 0
    last_ok: datetime | None = None
    hits: int = 0
    hit_decided: int = 0
    paid_hits: int = 0
    free_misses: int = 0
    # Calls per contract verdict word (`CallRecord.verdict`): `{"valid": 31, "catch_all": 4}`.
    # Folded and stored per day only: `publish` leaves it out until the word mappings are proven.
    verdicts: dict[str, int] = field(default_factory=dict)
    # Successful durations. `latency_seen` counts every one folded in; `latencies` keeps at most
    # `LATENCY_SAMPLE` of them, a uniform reservoir (Vitter's algorithm R) so a busy day's
    # percentiles are as honest as a quiet day's exact list. `latency_weights`, parallel to
    # `latencies`, is empty while a tally is one uniform sample and is filled by `merge`: a merged
    # window must weight each sample by the calls it stands for, or a day with ten thousand calls
    # and a day with ten would count the same and the window's p95 would be the quiet day's.
    latency_seen: int = 0
    latencies: list[int] = field(default_factory=list)
    latency_weights: list[float] = field(default_factory=list)

    def _weights(self) -> list[float]:
        if self.latency_weights:
            return list(self.latency_weights)
        if not self.latencies:
            return []
        return [self.latency_seen / len(self.latencies)] * len(self.latencies)

    def fold(self, *, status_code: int, created_at: datetime, duration_ms: int | None,
             hit: bool | None, cost_observed_micro: int | None, refused_by: str | None,
             verdict: str | None = None, rng: random.Random | None = None,
             empty_fails: bool = False, outcome: str | None = None,
             hit_from: str = "adapter", call_ref: str | None = None,
             routed_fallback: bool | None = None) -> bool:
        """Fold one audit row in. Returns False when the row is not evidence about the endpoint.

        Mirrors the predicates in `observed()` exactly; see its docstring for why each one is
        what it is.
        """
        if refused_by is not None:
            return False     # treg said no before a byte went upstream: the caller's account, not the endpoint
        success = self.count(1, last=created_at, status_code=status_code, hit=hit,
                             cost_observed_micro=cost_observed_micro, verdict=verdict,
                             empty_fails=empty_fails, outcome=outcome, hit_from=hit_from,
                             fallback=is_fallback(call_ref, routed_fallback))
        if success and duration_ms is not None:
            self.latency_seen += 1
            ms = int(duration_ms)
            if len(self.latencies) < LATENCY_SAMPLE:
                self.latencies.append(ms)
            else:
                slot = (rng or random).randrange(self.latency_seen)
                if slot < LATENCY_SAMPLE:
                    self.latencies[slot] = ms
        return True

    def count(self, calls: int, *, last: datetime, status_code: int, hit: bool | None,
              cost_observed_micro: int | None, verdict: str | None, empty_fails: bool,
              outcome: str | None, hit_from: str, fallback: bool = False) -> bool:
        """Count `calls` answered rows that are alike in all that decides, the newest made at
        `last`. Of the cost only the sign matters. Durations are the caller's to add. Returns
        whether these rows are successes."""
        self.n += calls
        success, failure = decided(status_code, hit, outcome, empty_fails)
        if failure:
            self.bad += calls
            if fallback:
                self.fallback_bad += calls
        if success:
            self.ok += calls
            if fallback:
                self.fallback_ok += calls
            if self.last_ok is None or last > self.last_ok:
                self.last_ok = last
        hit = found(hit, outcome, hit_from)
        if hit is not None:
            self.hit_decided += calls
            if hit:
                self.hits += calls
        elif success and cost_observed_micro is not None:
            if cost_observed_micro > 0:
                self.paid_hits += calls
            elif cost_observed_micro == 0:
                self.free_misses += calls
        if verdict is not None:
            self.verdicts[verdict] = self.verdicts.get(verdict, 0) + calls
        return success

    def first_choice_counts(self) -> tuple[int, int]:
        """Successful and failed calls after excluding router fallback attempts."""
        return max(0, self.ok - self.fallback_ok), max(0, self.bad - self.fallback_bad)

    def merge(self, other: "Tally") -> "Tally":
        """Sum two tallies (e.g. thirty days into a window). Samples concatenate with weights:
        each day's reservoir is uniform over that day, so a sample from a day with `seen` calls
        and `kept` samples stands for `seen / kept` calls, and the window's percentile is taken
        over those weights. A merged tally is never folded into again."""
        weights = self._weights() + other._weights()
        self.n += other.n
        self.ok += other.ok
        self.bad += other.bad
        self.fallback_ok += other.fallback_ok
        self.fallback_bad += other.fallback_bad
        if other.last_ok is not None and (self.last_ok is None or other.last_ok > self.last_ok):
            self.last_ok = other.last_ok
        self.hits += other.hits
        self.hit_decided += other.hit_decided
        self.paid_hits += other.paid_hits
        self.free_misses += other.free_misses
        for word, count in other.verdicts.items():
            self.verdicts[word] = self.verdicts.get(word, 0) + count
        self.latency_seen += other.latency_seen
        self.latencies = self.latencies + other.latencies
        self.latency_weights = weights
        return self

    def percentile(self, q: float) -> int | None:
        """Nearest-rank percentile of the successful durations, by weight when the samples stand
        for different numbers of calls (a merged window), plain when they are one uniform sample
        (a single day, or the live query's rows)."""
        if not self.latencies:
            return None
        if not self.latency_weights:
            return _pct(sorted(self.latencies), q)
        pairs = sorted(zip(self.latencies, self.latency_weights))
        total = sum(w for _, w in pairs)
        target = q * total - 1e-9      # the same rank rule as `_pct`, over weight instead of count
        acc = 0.0
        for value, weight in pairs:
            acc += weight
            if acc >= target:
                return int(value)
        return int(pairs[-1][0])


def joint_sample(parts: Sequence[tuple[int, list[int]]], rng: random.Random | None = None) -> list[int]:
    """One uniform sample of at most `LATENCY_SAMPLE` values from several, each given as how many
    values it was drawn from and a uniform sample of them that is full or holds them all. In random
    order, because a reader may take only the first few."""
    pick = rng or random
    ends = list(accumulate(seen for seen, _ in parts))
    total = ends[-1] if ends else 0
    drawn = Counter(bisect_right(ends, place)
                    for place in pick.sample(range(total), min(total, LATENCY_SAMPLE)))
    out = [value for i, k in drawn.items() for value in pick.sample(parts[i][1], k)]
    pick.shuffle(out)
    return out


def publish(endpoint_ids: Iterable[str], tallies: dict[str, Tally], *,
            per_success: set[str] | None = None, now: datetime | None = None) -> ObservationSnapshot:
    """Turn evidence into what the catalog may say about it: the floors, the rounding, and the
    honest emptiness for an endpoint nobody has called. Every reader path ends here."""
    at = now or _now()
    out: dict[str, dict] = {}
    for ep_id, t in tallies.items():
        hits, hit_decided = t.hits, t.hit_decided
        if ep_id in (per_success or ()):
            hits += t.paid_hits
            hit_decided += t.paid_hits + t.free_misses
        hit_rate = round(hits / hit_decided, 4) if hit_decided >= MIN_HIT_SAMPLES else None
        first_ok, first_bad = t.first_choice_counts()
        decided = first_ok + first_bad  # 4xx and router fallback attempts excluded
        if decided < MIN_SAMPLES:
            # Too few decided first-choice calls: say how thin the evidence is, claim nothing from it.
            out[ep_id] = {"samples": t.n, "decided": decided, "ok_rate": None,
                          "p50_ms": None, "p95_ms": None, "last_ok_days": None,
                          "hit_rate": hit_rate, "hit_samples": hit_decided}
            continue
        enough_latency = len(t.latencies) >= MIN_SAMPLES
        out[ep_id] = {
            "samples": t.n,
            # `decided` is the denominator of ok_rate (first-choice 2xx + 5xx). Anything aggregating
            # rates across endpoints must weight by this, not by `samples`, which still counts 4xx
            # and router fallback attempts.
            "decided": decided,
            "ok_rate": round(first_ok / decided, 4) if decided else None,
            # A rate may rest on five decided calls while only one succeeded. Calling that single
            # duration p50 AND p95 dresses one observation up as a distribution, so latency has
            # its own successful-sample floor.
            "p50_ms": t.percentile(0.50) if enough_latency else None,
            "p95_ms": t.percentile(0.95) if enough_latency else None,
            "last_ok_days": (at - t.last_ok).days if t.last_ok else None,
            "hit_rate": hit_rate, "hit_samples": hit_decided,
        }
    for ep_id in endpoint_ids:       # an endpoint nobody has called says so, rather than vanishing
        out.setdefault(ep_id, {"samples": 0, "decided": 0, "ok_rate": None,
                               "p50_ms": None, "p95_ms": None, "last_ok_days": None,
                               "hit_rate": None, "hit_samples": 0})
    return out


CALL_BANDS = (20, 50, 100, 1_000, 10_000, 100_000)


def call_band(n: int) -> int:
    """The largest band `n` reaches, or `n` itself below the first one."""
    return max((band for band in CALL_BANDS if band <= n), default=n)


def calls_label(n: int) -> str:
    """`call_band` in words: "7", "50+", "10k+"."""
    band = call_band(n)
    if band < CALL_BANDS[0]:
        return str(band)
    return f"{band // 1_000}k+" if band >= 1_000 else f"{band}+"


def banded(observed: EndpointObservation | None) -> EndpointObservation | None:
    """An observation as a reader outside this server gets it. Its call counts are lower bounds:
    exact ones, summed over the open catalog, are the registry's whole traffic. Rank and weight on
    the exact observation first."""
    if observed is None:
        return None
    return {key: call_band(value) if key in ("samples", "decided", "hit_samples") and value else value
            for key, value in observed.items()}


def usage_ranks(stats: ObservationSnapshot) -> dict[str, int]:
    """Each called endpoint's place by calls among `stats`, 1 the most called."""
    called = [endpoint_id for endpoint_id, observed in stats.items() if observed.get("samples")]
    called.sort(key=lambda endpoint_id: (-stats[endpoint_id]["samples"], endpoint_id))
    return {endpoint_id: place for place, endpoint_id in enumerate(called, 1)}


def window_days(now: datetime | None = None, *, days: int = WINDOW_DAYS) -> str:
    """The first UTC day (`YYYY-MM-DD`) a folded bucket must have to fall inside the window.

    The live query cuts at an exact instant thirty days back; the folded model is kept per whole
    day, so its window is that instant's day and everything after it — up to one day more of
    evidence, never less."""
    return ((now or _now()) - timedelta(days=days)).strftime("%Y-%m-%d")


def merged(rows: Iterable[tuple[str, Tally]]) -> dict[str, Tally]:
    """Sum per-day tallies into one per endpoint."""
    out: dict[str, Tally] = {}
    for ep_id, day_tally in rows:
        out.setdefault(ep_id, Tally()).merge(day_tally)
    return out


@dataclass(frozen=True)
class CostDay:
    """One team's routed calls of one routed endpoint on one UTC day (`RoutedCostDay`)."""

    endpoint_id: str
    day: str
    org_id: int
    calls: int
    hits: int
    charged_micro: int


def routed_costs(days: Iterable[CostDay], *, now: datetime | None = None) -> RoutedCostSnapshot:
    """Per routed endpoint, in integer micro-USD: what its logical calls were charged per hit, and
    how that cost per successful call spreads across teams.

    The average: everything a call was charged counts once, its misses included, over the calls
    that hit. The first window of `COST_WINDOWS` with at least `MIN_HIT_SAMPLES` hits from at least
    `MIN_COST_TEAMS` teams decides; an endpoint no window satisfies is left out. `hits` and `calls`
    are its sample, `window_days` its window and `computed_at` when.

    The spread: each team's own cost per successful call (what it was charged over its successful
    calls in the window; a team with none has no such cost and is left out), then the median and
    p90 across teams, each team weighted by its successful calls (`_weighted_rank`). It has its own
    window, the first with at least `MIN_HIT_SAMPLES` successful calls from at least
    `MIN_SPREAD_TEAMS` such teams (`distribution_window_days`, its first day
    `distribution_window_start`, `distribution_successes`); otherwise its fields are None.
    `first_day` is the earliest day of the endpoint's rows: at or before a window's first day, they
    cover that whole window. Only these sums and ranks leave here, never a team.

    The rows are sampled evidence, not accounts: audit sheds rows under load, and only calls whose
    every attempt was metered on treg's key count (`CallRecord.route_cost_hit`)."""
    at = now or _now()
    by_id: dict[str, list[CostDay]] = {}
    for d in days:
        by_id.setdefault(d.endpoint_id, []).append(d)
    out: RoutedCostSnapshot = {}
    for ep_id, rows in by_id.items():
        average: RoutedCost | None = None
        spread: RoutedCost | None = None
        for window in COST_WINDOWS:
            first = window_days(at, days=window)
            teams: dict[int, list[int]] = {}
            for d in rows:
                if d.day >= first:
                    t = teams.setdefault(d.org_id, [0, 0, 0])
                    t[0], t[1], t[2] = t[0] + d.charged_micro, t[1] + d.hits, t[2] + d.calls
            successes = sum(t[1] for t in teams.values())
            if successes < MIN_HIT_SAMPLES:
                continue
            if average is None and len(teams) >= MIN_COST_TEAMS:
                charged = sum(t[0] for t in teams.values())
                average = {"cost_per_hit_micro": (charged + successes // 2) // successes, "hits": successes,
                           "calls": sum(t[2] for t in teams.values()), "window_days": window}
            per_team = [((2 * c + n) // (2 * n), n) for c, n, _ in teams.values() if n]
            if spread is None and len(per_team) >= MIN_SPREAD_TEAMS:
                spread = {"cost_per_success_median_micro": _weighted_rank(per_team, 50),
                          "cost_per_success_p90_micro": _weighted_rank(per_team, 90),
                          "distribution_window_days": window, "distribution_window_start": first,
                          "distribution_successes": successes}
        if average is not None:
            out[ep_id] = {**average, **(spread or dict.fromkeys(_SPREAD_FIELDS)),
                          "first_day": min(d.day for d in rows),
                          "computed_at": at.isoformat(timespec="seconds") + "Z"}
    return out


_SPREAD_FIELDS = ("cost_per_success_median_micro", "cost_per_success_p90_micro",
                  "distribution_window_days", "distribution_window_start", "distribution_successes")


def _weighted_rank(pairs: list[tuple[int, int]], pct: int) -> int:
    """Nearest-rank percentile over `(value, weight)` pairs: the smallest value at or below which
    lies `pct` percent of the weight. `_pct`'s rule, by weight, in integers."""
    ordered = sorted(pairs)
    total, seen = sum(w for _, w in ordered), 0
    for value, weight in ordered:
        seen += weight
        if seen * 100 >= pct * total:
            return value
    return ordered[-1][0]


class EndpointObservationReader(Protocol):
    """Narrow read port used by Catalog views.

    The domain defines the aggregate's shape; bootstrap chooses whether it comes straight from
    Postgres, a process cache, or a future shared adapter. Callers never learn the storage choice.
    """

    async def get_many(self, endpoint_ids: Collection[str]) -> ObservationSnapshot: ...

    def peek_many(self, endpoint_ids: Collection[str]) -> ObservationSnapshot:
        """Return usable cached observations without starting a refresh or doing I/O."""
        ...

    def pending(self, endpoint_ids: Collection[str]) -> bool:
        """Whether an id `get_many` just left out is still being read (a cold cache), rather than
        unmeasured: a client may ask again shortly instead of showing "no data" for good."""
        ...

    async def routed_costs(self, endpoint_ids: Collection[str]) -> RoutedCostSnapshot:
        """`routed_costs` for these routed endpoints; an id left out has no publishable value."""
        ...


def _now() -> datetime:
    # Naive UTC — CallRecord.created_at is TIMESTAMP WITHOUT TIME ZONE (models._now).
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _pct(sorted_values: list[int], q: float) -> int | None:
    """Nearest-rank percentile: the smallest value at or above which lie `q` of the samples
    (rank `ceil(q * n)`). Deliberately not interpolated: these are milliseconds off a wire, and a
    reader comparing providers gains nothing from a fractional millisecond. `Tally.percentile`
    applies the same rule over weighted samples, so a merged window and a live aggregate of the
    same rows agree to the millisecond."""
    if not sorted_values:
        return None
    n = len(sorted_values)
    k = max(1, min(n, math.ceil(q * n - 1e-9)))
    return int(sorted_values[k - 1])


MIN_HIT_SAMPLES = 20     # a hit rate below this many decided lookups is published as None


async def observed(
    db: AsyncSession, endpoint_ids: list[str], *, days: int = WINDOW_DAYS,
    per_success: set[str] | None = None,
) -> ObservationSnapshot:
    """Per endpoint id: `{samples, ok_rate, p50_ms, p95_ms, last_ok_days}`.

    Cost drift (what we estimated vs what the provider charged) is deliberately NOT here — it is
    already `reconcile.price_drift`, computed over the same rows for a different audience. Two
    implementations of one number is how they start disagreeing.

    `endpoint_ids` is expected to be small — one endpoint and its capability siblings — so this is
    two bounded queries, not a scan of the audit table.

    A 4xx counts as a **failure of the call**, not of the endpoint: it usually means the caller sent
    the wrong parameters. It is excluded from `ok_rate` entirely rather than counted against the
    provider, because otherwise one agent's bad query would make a healthy endpoint look broken to
    everybody. Only 2xx (success) and 5xx/timeouts (the provider's fault) decide the rate.

    **405 is the exception**, and it is one the rule's own justification demands. "The caller sent
    the wrong parameters" cannot apply to a method the caller was never allowed to pick: a catalog
    call whose method differs from the recorded one is refused with a 400 before it is relayed. So a
    405 coming back from the provider says the recorded method is wrong — a stale catalog contract,
    not a bad query — and it is counted as decided against the endpoint.

    **A row's own `outcome` comes before all of that** (`decided`): a row says what its answers
    mean, so a 2xx it declares an error is no success, a 4xx it declares a miss is judged as one,
    and neither an error nor an answer it declares `not_found` is held against it. `failed` is the
    one outcome not judged by its rules: the provider's declared own-failure answer, or
    a 401 or a declared 403 that refused treg's own key, counted against the endpoint.
    """
    ids = [e for e in dict.fromkeys(endpoint_ids) if e]
    if not ids:
        return {}
    since = _now() - timedelta(days=days)
    from .results import hit_source
    from .store import empty_is_failure
    strict = [e for e in ids if empty_is_failure(e)]
    # `found`, in SQL: the adapter's `hit`, the row's own `outcome`, or nothing.
    sources = {e: hit_source(e) for e in ids}
    by_adapter = CallRecord.endpoint_id.in_([e for e in ids if sources[e] == "adapter"])
    by_outcome = CallRecord.endpoint_id.in_([e for e in ids if sources[e] == "outcome"])
    is_hit = or_(by_adapter & CallRecord.hit.is_(True), by_outcome & (CallRecord.outcome == "hit"))
    is_miss = or_(by_adapter & CallRecord.hit.is_(False), by_outcome & (CallRecord.outcome == "miss"))
    undecided = case((or_(is_hit, is_miss), 0), else_=1) == 1      # NULL-safe `not`
    # `decided`, in SQL: a row's own `outcome` first, else the status rule with `empty_fails`.
    in_strict = CallRecord.endpoint_id.in_(strict) if strict else false()
    legacy = CallRecord.outcome.is_(None)
    empty = in_strict & (CallRecord.status_code < 300) & CallRecord.hit.is_(False)
    good = or_(legacy & (CallRecord.status_code < 300) & not_(empty),
               CallRecord.outcome == "hit",
               (CallRecord.outcome == "miss") & not_(in_strict))
    bad = or_(legacy & ((CallRecord.status_code >= 500) | (CallRecord.status_code == 405) | empty),
              CallRecord.outcome == "failed",
              (CallRecord.outcome == "miss") & in_strict,
              (CallRecord.outcome == "error") & in_strict & CallRecord.hit.is_(False))
    legacy_fallback = (
        CallRecord.routed_fallback.is_(None)
        & or_(*(CallRecord.call_ref.like(f"_%:r{d}%") for d in "123456789"))
        & not_(CallRecord.call_ref.like("%:r%:%"))
    )
    fallback = or_(CallRecord.routed_fallback.is_(True), legacy_fallback)

    rows = (await db.execute(
        select(
            CallRecord.endpoint_id,
            func.count().label("n"),
            func.sum(case((good, 1), else_=0)).label("ok"),
            # 5xx, plus 405: on a catalog call the method is the catalog's, not the caller's.
            func.sum(case((bad, 1), else_=0)).label("bad"),
            func.sum(case((good & fallback, 1), else_=0)).label("fallback_ok"),
            func.sum(case((bad & fallback, 1), else_=0)).label("fallback_bad"),
            # LAST OK means last SUCCESS, not the last call.
            func.max(case((good, CallRecord.created_at))).label("last_ok"),
            # HIT RATE: `found`, plus — for per-success endpoints, which bill only when they found
            # something — the provider's own zero-cost signal on rows it leaves undecided.
            # `per_success` says which endpoints the fallback applies to.
            func.sum(case((is_hit, 1), else_=0)).label("hits"),
            func.sum(case((or_(is_hit, is_miss), 1), else_=0)).label("hit_decided"),
            func.sum(case((undecided & good
                           & (CallRecord.cost_observed_micro > 0), 1), else_=0)).label("paid_hits"),
            func.sum(case((undecided & good
                           & (CallRecord.cost_observed_micro == 0), 1), else_=0)).label("free_misses"),
        )
        .where(CallRecord.endpoint_id.in_(ids), CallRecord.created_at >= since,
               # treg's own refusals (paywall 402s, caps, bad requests never relayed) are facts
               # about the CALLER's account, not the endpoint — they must not even count as
               # samples, or a burst of refused calls dresses itself up as evidence.
               CallRecord.refused_by.is_(None))
        .group_by(CallRecord.endpoint_id)
    )).all()

    lat = (await db.execute(
        select(CallRecord.endpoint_id, CallRecord.duration_ms)
        .where(CallRecord.endpoint_id.in_(ids), CallRecord.created_at >= since,
               CallRecord.duration_ms.is_not(None), good)
        .limit(_MAX_ROWS)
    )).all()
    by_id: dict[str, list[int]] = {}
    for ep_id, ms in lat:
        by_id.setdefault(ep_id, []).append(int(ms))

    tallies: dict[str, Tally] = {}
    for ep_id, n, ok, bad, fallback_ok, fallback_bad, last_ok, hits, hit_decided, paid_hits, free_misses in rows:
        tallies[ep_id] = Tally(
            n=int(n or 0), ok=int(ok or 0), bad=int(bad or 0),
            fallback_ok=int(fallback_ok or 0), fallback_bad=int(fallback_bad or 0),
            last_ok=last_ok,
            hits=int(hits or 0), hit_decided=int(hit_decided or 0),
            paid_hits=int(paid_hits or 0), free_misses=int(free_misses or 0),
            latency_seen=len(by_id.get(ep_id, [])), latencies=by_id.get(ep_id, []),
        )
    return publish(ids, tallies, per_success=per_success)
