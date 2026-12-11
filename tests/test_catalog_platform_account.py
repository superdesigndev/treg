"""The CI guard on a provider's set of `platform_account` names (scripts/catalog_platform_account.py)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "catalog_platform_account", Path(__file__).resolve().parent.parent / "scripts" / "catalog_platform_account.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def _file(*rows: str) -> str:
    body = "".join(f"- id: v.{i}\n" + (f"  platform_account: {r}\n" if r else "") for i, r in enumerate(rows))
    return "provider: vendor\nendpoints:\n" + body


def test_moving_a_row_between_names_already_in_use_passes():
    before = guard.accounts({"v.yaml": _file("a", "b")})
    after = guard.accounts({"v.yaml": _file("b", "a")})
    assert guard.changes(before, after) == []


def test_a_name_added_removed_or_a_first_name_fails():
    assert guard.changes(guard.accounts({"v.yaml": _file("a")}), guard.accounts({"v.yaml": _file("a", "b")})) \
        == ["vendor: adds b"]
    assert guard.changes(guard.accounts({"v.yaml": _file("a", "b")}), guard.accounts({"v.yaml": _file("a", None)})) \
        == ["vendor: removes b"]
    assert guard.changes(guard.accounts({"v.yaml": _file(None)}), guard.accounts({"v.yaml": _file("a")})) \
        == ["vendor: adds a"], "a provider gaining its first name stops pooling"


def test_a_name_set_through_a_yaml_anchor_counts():
    text = "provider: vendor\nendpoints:\n- id: v.0\n  platform_account: &acct a\n- id: v.1\n  platform_account: *acct\n"
    assert guard.accounts({"v.yaml": text}) == {"vendor": frozenset({"a"})}

