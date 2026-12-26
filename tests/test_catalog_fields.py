"""The catalog's keys are the ones `schema/fields.yaml` lists, whose changes CODEOWNERS guards."""

from __future__ import annotations

import pytest

from treg.domain.catalog.routing import contracts
from treg.domain.catalog.schema import read_yaml, violations
from treg.domain.catalog.schema.export import json_schemas

FIELDS = violations.VIOLATIONS_FILE.with_name("fields.yaml")


def accepted() -> dict[str, set[str]]:
    schema = json_schemas()["endpoint-file.schema.json"]
    return {"EndpointFile": set(schema["properties"]),
            **{name: set(model["properties"]) for name, model in schema["$defs"].items() if model.get("properties")},
            "contract": set(contracts.CONTRACT_KEYS), "adapter": set(contracts.ADAPTER_KEYS)}


def differences(code: dict[str, set[str]], listed: dict[str, dict[str, str]]) -> list[str]:
    known = {(section, key) for section, keys in code.items() for key in keys}
    named = {(section, key) for section, keys in listed.items() for key in keys}
    return ([f"{section}.{key} is new: use an existing key, or list it in fields.yaml with what it says and "
             "justify it in the pull request" for section, key in sorted(known - named)]
            + [f"{section}.{key} is listed in fields.yaml but the code does not accept it: remove it"
               for section, key in sorted(named - known)])


def test_the_catalog_accepts_exactly_the_listed_keys():
    listed = read_yaml(FIELDS)
    problems = differences(accepted(), listed)
    assert not problems, "\n".join(problems)
    assert not [f"{section}.{key}" for section, keys in listed.items() for key, says in keys.items()
                if not isinstance(says, str) or not says.strip()]


@pytest.mark.parametrize("section", ["V2Row", "Price", "contract", "adapter"])
def test_a_new_key_and_a_stale_entry_are_both_named(section):
    listed = {"V2Row": {"id": "x"}, "Price": {"value": "x"}, "contract": {"miss": "x"}, "adapter": {"out": "x"}}
    code = {name: set(keys) for name, keys in listed.items()}
    code[section] = {"surprise"}
    new, stale = differences(code, listed)
    assert new.startswith(f"{section}.surprise is new")
    assert stale.startswith(f"{section}.") and stale.endswith("remove it")
