#!/usr/bin/env python3
"""Fail when a provider's set of `platform_account` names changes against a base branch.

    uv run --no-project --with pyyaml python scripts/catalog_platform_account.py --base origin/main

A row's `platform_account` names the treg account that alone serves it, and every deployment's
private `TREG_PLATFORM_ACCOUNTS` must configure that name (docs/context/architecture/proxy-model.md).
A name added to a provider needs a new account there; a name removed leaves one unused; a provider
gaining its first name stops pooling its accounts. None of that is visible to CI, so any change to a
provider's set of names fails here unless the pull request carries the `platform-account-change`
label (`--allow-change` by hand). Moving a row between names the provider already uses passes.
"""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "src" / "treg" / "catalog"
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def accounts(texts: dict[str, str]) -> dict[str, frozenset[str]]:
    """provider -> the `platform_account` names its rows use, over the given catalog files."""
    named: dict[str, set[str]] = {}
    for text in texts.values():
        data = yaml.load(text, Loader=_LOADER)
        if not isinstance(data, dict) or not isinstance(data.get("endpoints"), list):
            continue
        provider = str(data.get("provider") or "").lower()
        for row in data["endpoints"]:
            if isinstance(row, dict) and row.get("platform_account"):
                named.setdefault(provider, set()).add(str(row["platform_account"]).strip())
    return {provider: frozenset(names) for provider, names in named.items()}


def changes(before: dict[str, frozenset[str]], after: dict[str, frozenset[str]]) -> list[str]:
    out = []
    for provider in sorted(before.keys() | after.keys()):
        was, now = before.get(provider, frozenset()), after.get(provider, frozenset())
        if was == now:
            continue
        parts = []
        if now - was:
            parts.append(f"adds {', '.join(sorted(now - was))}")
        if was - now:
            parts.append(f"removes {', '.join(sorted(was - now))}")
        out.append(f"{provider}: {' and '.join(parts)}")
    return out


def base_texts(base: str, directory: Path) -> dict[str, str]:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True,
                              text=True).stdout
    prefix = directory.relative_to(ROOT).as_posix()
    names = [n for n in git("ls-tree", "--name-only", f"{base}:{prefix}").splitlines()
             if n.endswith(".yaml")]
    return {n: git("show", f"{base}:{prefix}/{n}") for n in names}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", metavar="REF", required=True)
    parser.add_argument("--allow-change", action="store_true",
                        help="report changes but pass (the platform-account-change label)")
    args = parser.parse_args(argv)
    found = changes(accounts(base_texts(args.base, CATALOG)),
                    accounts({p.name: p.read_text() for p in sorted(CATALOG.glob("*.yaml"))}))
    for line in found:
        print(line)
    if not found:
        print(f"no provider's platform_account names changed against {args.base}")
        return 0
    if args.allow_change:
        print("platform_account names changed; allowed (platform-account-change)")
        return 0
    print("platform_account names changed. Every deployment's TREG_PLATFORM_ACCOUNTS must name "
          "the same accounts, or those rows are refused. Once that is arranged, add the "
          "`platform-account-change` label to the pull request.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
