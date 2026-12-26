#!/usr/bin/env python3
"""Write the loaded catalog as canonical JSON, or compare two such dumps.

    uv run python scripts/catalog_dump.py [--views] OUT.json [--catalog DIR]
    uv run python scripts/catalog_dump.py [--views] --compare BASE.json CANDIDATE.json [--declared-in PR_BODY.md]

The dump is what readers consume after `catalog_store.load()`: every field of the loaded `Catalog`
(each served row by id, the discovery order as ids, provider facts, rates, taxonomy, aliases, routing
contracts and adapters) plus each row's priced cost view, with sorted keys. A dataclass field that
holds its default is left out, so a new field nobody sets yet leaves the dump unchanged, while a set
value that falls back to its default still shows as a missing key. It imports `treg` from
the running environment and reads that checkout's catalog, or the catalog directory `--catalog`
names, with the violation list of the checkout it belongs to. When a pull request changes loader,
schema or validator source, CI dumps the base checkout's catalog with the base and with the merge
result's code, and fails on any byte difference, naming the first differing path: the loader serves
today's catalog unchanged (.github/workflows/replay.yml).
A pull request that means to change how existing rows are served lists the dotted paths it changes,
as globs, one per line in a fenced `dump-declared` block of its body (`--declared-in`); a difference
at a declared path passes, any other still fails.

`--views` snapshots price, CLI and routing views on each checkout's own catalog. New ids pass.
Changes to existing ids and removals need a `views-declared` block (e.g. `views.demo.*.cost_usd`).
"""

from __future__ import annotations

import dataclasses
import json
import re
import sys
from fnmatch import fnmatchcase
from inspect import signature
from pathlib import Path


def _default(f: dataclasses.Field) -> object:
    if f.default is not dataclasses.MISSING:
        return f.default
    if f.default_factory is not dataclasses.MISSING:
        return f.default_factory()
    return dataclasses.MISSING


def _plain(value: object) -> object:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        # nested dataclasses come back through this hook from json.dumps
        return {f.name: v for f in dataclasses.fields(value)
                if (v := getattr(value, f.name)) != _default(f)}
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", by_alias=True)
    raise TypeError(f"{type(value).__name__} is not JSON")


def _views(cat) -> dict:
    from treg.domain.catalog.routing import plan
    from treg.routers.views import catalog

    # The base checkout may predate endpoint-aware miss pricing.
    with_endpoint = hasattr(plan, "bills_miss") and "endpoint" in signature(plan.bills_miss).parameters
    views = {}
    for eid, ep in cat.by_id.items():
        cv = cat.cost_view(ep.get("cost"), ep.get("provider"))
        miss_args = {"endpoint": ep} if with_endpoint else {}
        rows = (ep.get("reserve") or (cv or {}).get("reserve") or {}).get("rows") or {}
        top = rows.get("platform_max") or rows.get("max") or 100
        view = {
            "usd": (cv or {}).get("usd"),
            "usd_min": (cv or {}).get("usd_min"),
            "advertised_usd": cat.advertised_usd(cv) if hasattr(cat, "advertised_usd") else None,
            "platform_eligible": cat.platform_eligible(ep) if hasattr(cat, "platform_eligible") else None,
            "cost_usd": catalog.cost_usd(cv) if hasattr(catalog, "cost_usd") else None,
            "price_table": (catalog.price_table_view(cv) or None) if hasattr(catalog, "price_table_view") else None,
            "cost_at": {str(n): plan.cost_at(cv, {"limit": n}) for n in (1, 10, top)}
                       if hasattr(plan, "cost_at") else None,
            "bills_miss": plan.bills_miss(cv, **miss_args) if hasattr(plan, "bills_miss") else None,
            "miss_charge_micro": (plan.miss_charge_micro(cv, {"limit": 1}, **miss_args)
                                  if hasattr(plan, "miss_charge_micro") else None),
        }
        if ep.get("kind") == "routed":
            cost = ep.get("cost") or {}
            view.update(miss_billed_by=ep.get("miss_billed_by"), varies=cost.get("varies"),
                        range=ep.get("cost_range_usd"), note=cost.get("note"))
        views[eid] = view
    return views


def dump(directory: Path | None = None, *, views: bool = False) -> str:
    from treg.domain.catalog import store

    # CI runs this script on the base checkout's code too, which may predate the seam.
    if hasattr(store, "configure_table_price"):
        from treg.application.call import cost
        if hasattr(cost, "table_price"):
            store.configure_table_price(cost.table_price)
    if directory is not None:
        from treg.domain.catalog.schema import violations

        listed = directory.parent / "domain/catalog/schema/violations.yaml"
        if listed.is_file():
            violations.VIOLATIONS_FILE = listed
            violations.load.cache_clear()
    cat = store.load(directory=directory)
    if views:
        doc = {"views": _views(cat)}
    else:
        doc = {f.name: getattr(cat, f.name) for f in dataclasses.fields(cat) if f.init}
        doc["endpoints"] = [ep["id"] for ep in cat.endpoints]
        doc["cost_views"] = {eid: cat.cost_view(ep.get("cost"), ep.get("provider")) for eid, ep in cat.by_id.items()}
    return json.dumps(doc, sort_keys=True, ensure_ascii=False, default=_plain) + "\n"


def differences(old: object, new: object, at: str = ""):
    """Every dotted path at which two dumps differ, keys and indexes in sorted order."""
    if old == new:
        return
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys()):
            path = f"{at}.{key}" if at else key
            if key not in old or key not in new:
                yield path
            else:
                yield from differences(old[key], new[key], path)
        return
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        for i, (a, b) in enumerate(zip(old, new)):
            yield from differences(a, b, f"{at}.{i}" if at else str(i))
        return
    yield at or "(root)"


def first_difference(old: object, new: object, at: str = "") -> str | None:
    """The dotted path of the first place two dumps differ."""
    return next(differences(old, new, at), None)


def declared_paths(body: str, *, views: bool = False) -> list[str]:
    """The globs in a pull request body's matching fenced blocks; `#` starts a reason."""
    fence = r"^```views-declared[ \t]*\r?\n(.*?)^```" if views else r"```dump-declared[^\n]*\n(.*?)```"
    return [glob for block in re.findall(fence, body, re.S | re.M)
            for line in block.splitlines() if (glob := line.split("#", 1)[0].strip())]


def compare(base: dict, candidate: dict, declared: list[str] = ()) -> list[str]:
    def undeclared(paths) -> list[str]:
        return [p for p in paths if not any(fnmatchcase(p, glob) for glob in declared)]

    paths = list(differences(base, candidate))
    out = [f"declared {glob}: {sum(fnmatchcase(p, glob) for p in paths)} difference(s)" for glob in declared]
    left = undeclared(paths)
    if left:
        out.append(f"first difference: {left[0]}")
    missing = object()
    for section in sorted(base.keys() | candidate.keys()):
        old, new = base.get(section, missing), candidate.get(section, missing)
        if not undeclared(differences(old, new, section)):
            continue
        if isinstance(old, dict) and isinstance(new, dict):
            keys = sorted(k for k in old.keys() | new.keys()
                          if undeclared(differences(old.get(k, missing), new.get(k, missing), f"{section}.{k}")))
            out.append(f"{section}: {len(keys)} differ: {', '.join(keys[:20])}{' ...' if len(keys) > 20 else ''}")
        else:
            out.append(f"{section}: differs")
    return out


@dataclasses.dataclass(frozen=True)
class _ViewNumber:
    """Keep a JSON number distinct from a boolean in a view diff (Python equates 1 and True)."""
    token: str


def main(argv: list[str]) -> int:
    views = "--views" in argv
    if views:
        argv = [arg for arg in argv if arg != "--views"]
    if len(argv) in (3, 5) and argv[0] == "--compare" and argv[3:4] in ([], ["--declared-in"]):
        base, candidate = (Path(p).read_text(encoding="utf-8") for p in argv[1:3])
        subject = "The catalog views are" if views else "The loaded catalog is"
        if base == candidate:
            print(f"{subject} byte-identical.")
            return 0
        declared = declared_paths(Path(argv[4]).read_text(encoding="utf-8"), views=views) if len(argv) == 5 else []
        if views:
            old, new = (json.loads(s, parse_int=_ViewNumber, parse_float=_ViewNumber) for s in (base, candidate))
            added = new["views"].keys() - old["views"].keys()
            for eid in added:
                del new["views"][eid]
            if added:
                print(f"views: {len(added)} new endpoint(s) skipped")
                if old == new:
                    return 0
        else:
            old, new = json.loads(base), json.loads(candidate)
        lines = compare(old, new, declared)
        if old == new:
            lines.append("the dumps differ in formatting only")
        elif not any(line.startswith("first difference: ") for line in lines):
            passed = "The catalog views differ" if views else "The loaded catalog differs"
            print("\n".join(lines + [f"{passed} only at the declared paths."]))
            return 0
        print("\n".join(lines))
        return 1
    if len(argv) in (1, 3) and argv[1:2] in ([], ["--catalog"]):
        directory = Path(argv[2]) if len(argv) == 3 else None
        Path(argv[0]).write_text(dump(directory, views=views), encoding="utf-8")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
