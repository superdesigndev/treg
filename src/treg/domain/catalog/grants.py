"""Catalog entries in a member's tool_access list."""

from __future__ import annotations

from collections.abc import Collection

from .store import Catalog

PREFIX = "catalog:"
ALL = PREFIX + "all"
EXCEPT_PREFIX = "catalog:except:"


class UnknownGrant(ValueError):
    """An invalid catalog entry, with a correction when one is known."""


def canonical(cat: Catalog, entry: str) -> str:
    """Validate a new grant and store an alias under its current endpoint ID."""
    if entry.startswith(EXCEPT_PREFIX):
        target = entry.removeprefix(EXCEPT_PREFIX)
        index = _index(cat)
        if target in index.providers:
            return entry
        endpoint = _live_endpoint(cat, target)
        if endpoint in index.readers:
            raise UnknownGrant(f"{endpoint!r} only checks jobs other tools start. Exclude the tool that starts the job.")
        return EXCEPT_PREFIX + endpoint
    if entry.startswith(PREFIX):
        slug = entry[len(PREFIX):]
        if entry == ALL or slug in _index(cat).providers:
            return entry
        target = cat.id_of(slug)
        if target in cat.by_id:
            raise UnknownGrant(f"use the endpoint ID {target!r} without the {PREFIX!r} prefix")
        raise UnknownGrant(f"unknown catalog provider {slug!r}")
    return _live_endpoint(cat, entry)


def _live_endpoint(cat: Catalog, entry: str) -> str:
    ep = cat.by_id.get(cat.id_of(entry))
    if ep is None:
        if entry in _index(cat).providers:
            raise UnknownGrant(f"use {PREFIX + entry!r} to grant every catalog tool from {entry!r}")
        raise UnknownGrant(f"unknown tool/skill(s): {entry}")
    if status := ep.get("status"):
        successor = ep.get("superseded_by")
        raise UnknownGrant(f"{ep['id']!r} is {status}" + (f". Use {successor!r} instead" if successor else ""))
    return ep["id"]


def is_reader(cat: Catalog, endpoint_id: str) -> bool:
    """Whether `endpoint_id` is a poll or result reader referenced by an async starter."""
    return cat.id_of(endpoint_id) in _index(cat).readers


def excluded(cat: Catalog, ep: dict, access: Collection[str]) -> bool:
    """Match only the tool's own IDs and providers, never starters or parent routes."""
    current = cat.id_of(ep["id"])
    if EXCEPT_PREFIX + current in access or EXCEPT_PREFIX + ep["provider"] in access:
        return True
    former = _index(cat).former_exclusions.get(current)
    return former is not None and not former.isdisjoint(access)


def names_of(cat: Catalog, endpoint_id: str) -> frozenset[str]:
    """Exact IDs, including former IDs and the starters of jobs this endpoint reads."""
    current = cat.id_of(endpoint_id)
    return _index(cat).named.get(current, frozenset({current}))


def openers_of(cat: Catalog, ep: dict, route: str | None) -> frozenset[str]:
    """Wildcards and routed tools covering this call or the job it reads."""
    index = _index(cat)
    routes = index.job_routes.get(ep["id"], frozenset())
    if route:
        routes = routes | names_of(cat, route)
    entries = {ALL, PREFIX + ep["provider"]}
    if routes:
        entries.update(routes)
        entries.add(PREFIX + "treg")
    return frozenset(entries)


class _Index:
    def __init__(self, cat: Catalog) -> None:
        self.providers = {e["provider"] for e in cat.endpoints}
        starters: dict[str, set[str]] = {}
        routes: dict[str, set[str]] = {}
        for ep in cat.endpoints:
            descriptor = ep.get("async") or {}
            for reader in ((descriptor.get("poll") or {}).get("endpoint"),
                           (descriptor.get("result") or {}).get("fetch")):
                if reader:
                    starters.setdefault(cat.id_of(reader), set()).add(ep["id"])
            for child in ep.get("routed_children") or ():
                routes.setdefault(cat.id_of(child), set()).add(ep["id"])
        self.readers = set(starters)
        self.former_exclusions: dict[str, set[str]] = {}
        successors = {ep["id"]: cat.id_of(ep["superseded_by"]) for ep in cat.by_id.values()
                      if ep.get("superseded_by")}
        for old, current in (cat.id_aliases | successors).items():
            provider = cat.by_id[old]["provider"] if old in successors else old.partition(".")[0]
            seen = {old}
            while current and current not in seen:
                seen.add(current)
                self.former_exclusions.setdefault(current, set()).update((EXCEPT_PREFIX + old, EXCEPT_PREFIX + provider))
                current = successors.get(current)
        self.named = {key: frozenset(cat.recorded_as({key} | starters.get(key, set())))
                      for key in starters.keys() | set(cat.id_aliases.values())}
        self.job_routes = {reader: frozenset(cat.recorded_as(r for s in ids for r in routes.get(s, ())))
                           for reader, ids in starters.items()}


def _index(cat: Catalog) -> _Index:
    if cat._grants is None:
        object.__setattr__(cat, "_grants", _Index(cat))
    return cat._grants
