"""Output experiments: which arm of each running experiment a caller is in, for catalog answers
and team MCP replies (docs/context/architecture/data-model.md, "Output experiments").

An experiment is a factor: a fixed set of arms (`FACTORS`, the control first), dealt by
`hash(salt, unit) % 100` over integer weights that sum to 100. Each factor has its own salt, so
factors run at the same time and cross. Pure: the unit comes from the bearer alone, never from the
database or a service.
"""
from __future__ import annotations

import functools
import hashlib
import itertools
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from ..config import get_settings
from ..domain.identity import mcp_oauth, session
from .caller_keys import caller_key

log = logging.getLogger("treg.output_experiments")

Arms = Mapping[str, str]
CONTROL: Arms = MappingProxyType({})   # in no factor: every view's control output

# factor -> its arms, the control first. A view branches only on a factor named here; `aa` changes
# nothing, so it measures the assignment and the pipeline themselves. `routed_price` and
# `price_units` are read by `routers.views.prices`.
FACTORS: dict[str, tuple[str, ...]] = {
    "aa": ("a", "b"),
    "routed_price": ("control", "typical_p90"),
    "routed_price_v2": ("control", "typical", "typical_p90"),
    "price_units": ("control", "per_1k"),
    "mcp_free_handoff": ("control", "handoff"),
    "mcp_get_siblings": ("control", "cap_10"),
    "mcp_media_lift": ("control", "lift"),
    "mcp_routed_list_template": ("control", "output_only"),
    "public_skill": ("control", "hidden"),
    "skill_pick": ("phrases", "task"),
}


@dataclass(frozen=True)
class Factor:
    name: str
    weights: tuple[tuple[str, int], ...]   # (arm, weight) in `FACTORS` order, weights summing to 100
    salt: str
    enabled: bool

    def arm(self, unit: str) -> str:
        at = bucket(self.salt, unit)
        edges = itertools.accumulate(weight for _, weight in self.weights)
        return next(arm for (arm, _), edge in zip(self.weights, edges) if at < edge)


def bucket(salt: str, unit: str) -> int:
    return int(hashlib.sha256(f"{salt}\x1f{unit}".encode()).hexdigest()[:8], 16) % 100


def unit_of(token: str) -> str | None:
    """Who is dealt: the user a signed token names (an identity token, a team's Default key, an MCP
    OAuth access token; one user id space, so one person has one arm on the CLI and MCP and keeps it
    across an OAuth refresh), else the bearer itself (a hash-backed per-team key). None for no token."""
    if not token:
        return None
    if (claims := session.signed_claims(token)) is not None:
        return f"user:{claims['uid']}"
    if (claims := mcp_oauth.read_access_token_any(token)) is not None:
        return f"user:{claims['sub']}"
    return f"token:{caller_key(token)}"


def _factor(name: object, spec: object) -> Factor:
    if not isinstance(name, str) or name not in FACTORS:
        raise ValueError(f"unknown factor {name!r}")
    if not isinstance(spec, dict) or not set(spec) <= {"arms", "salt", "enabled"}:
        raise ValueError(f"{name}: expected an object with arms, salt and enabled")
    enabled = spec.get("enabled", True)
    arms, salt = spec.get("arms"), spec.get("salt")
    if not isinstance(enabled, bool):
        raise ValueError(f"{name}: enabled must be true or false")
    if not isinstance(arms, dict) or set(arms) != set(FACTORS[name]):
        raise ValueError(f"{name}: arms must be exactly {', '.join(FACTORS[name])}")
    weights = tuple((arm, arms[arm]) for arm in FACTORS[name])
    if any(type(w) is not int or w < 0 for _, w in weights) or sum(w for _, w in weights) != 100:
        raise ValueError(f"{name}: weights must be whole numbers summing to 100")
    if not isinstance(salt, str) or not salt.strip():
        raise ValueError(f"{name}: salt must be a non-empty string")
    return Factor(name, weights, salt, enabled)


@functools.lru_cache(maxsize=4)
def _parse(raw: str) -> tuple[Factor, ...]:
    if not raw.strip():
        return ()
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("expected an object of factors")
        factors = [_factor(name, spec) for name, spec in data.items()]
        if {"routed_price", "routed_price_v2"} <= {f.name for f in factors if f.enabled}:
            raise ValueError("enable only one routed price experiment")
        if len({f.salt for f in factors}) != len(factors):
            raise ValueError("two factors share a salt, so their arms would not be independent")
    except (TypeError, ValueError) as exc:
        log.error("output_experiments ignored, every caller sees the control output: %s", exc)
        return ()
    return tuple(f for f in factors if f.enabled)


def running() -> tuple[Factor, ...]:
    """The enabled factors of `output_experiments`. A malformed value runs none, logged once."""
    return _parse(get_settings().output_experiments)


def arms(token: str) -> dict[str, str]:
    """The caller's arm in every running factor. A caller without a token is in none and sees the
    control output."""
    factors = running()
    if not factors:
        return {}
    unit = unit_of(token)
    if unit is None:
        return {}
    return {f.name: f.arm(unit) for f in factors}


def properties(dealt: Arms) -> dict[str, str]:
    """The arms as flat event properties, `exp_<factor>`."""
    return {f"exp_{name}": arm for name, arm in dealt.items()}
