from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"

ENTRY_MODULES = {
    "treg.domain.catalog.routing": {
        "ad_hashes",
        "contracts",
        "health",
        "paths",
        "plan",
        "quality",
        "row_filters",
        "rules",
        "segment_lookup",
        "segments",
        "x_operators",
    },
    "treg.domain.catalog.schema": {"paths"},
}


def _name_of(path: Path) -> str:
    parts = list(path.relative_to(SRC).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _is_module(dotted: str) -> bool:
    base = SRC.joinpath(*dotted.split("."))
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def _is_package(dotted: str) -> bool:
    return (SRC.joinpath(*dotted.split(".")) / "__init__.py").is_file()


def _domain_of(dotted: str) -> str | None:
    parts = dotted.split(".")
    return (
        ".".join(parts[:3])
        if parts[:2] == ["treg", "domain"] and len(parts) > 2
        else None
    )


def _resolve(path: Path, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    base = _name_of(path).split(".")
    if path.name != "__init__.py":
        base = base[:-1]
    base = base[: len(base) - (node.level - 1)]
    return ".".join(base + ([node.module] if node.module else []))


def _past_entry(module: str) -> bool:
    parts = module.split(".")
    for depth in range(4, len(parts)):
        package = ".".join(parts[:depth])
        if _is_package(package) and parts[depth] not in ENTRY_MODULES.get(
            package, set()
        ):
            return True
    return False


def _violations(path: Path) -> list[str]:
    me = _name_of(path)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    domain_modules = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        target = _resolve(path, node)
        domain = _domain_of(target)
        if domain is None or _domain_of(me) == domain:
            continue
        if _past_entry(target):
            found.append(f"{me}:{node.lineno} imports {target}")
        for alias in node.names:
            full = f"{target}.{alias.name}"
            if _is_module(full):
                domain_modules[alias.asname or alias.name] = full
                if _past_entry(full):
                    found.append(f"{me}:{node.lineno} imports {full}")
            elif alias.name.startswith("_") and not alias.name.startswith("__"):
                found.append(f"{me}:{node.lineno} imports private {full}")
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in domain_modules
            and node.attr.startswith("_")
            and not node.attr.startswith("__")
        ):
            found.append(
                f"{me}:{node.lineno} reads private {domain_modules[node.value.id]}.{node.attr}"
            )
    return found


def test_code_outside_a_domain_uses_only_its_public_names_and_entry_modules():
    found = [
        v for path in sorted((SRC / "treg").rglob("*.py")) for v in _violations(path)
    ]
    assert not found, (
        "Outside a domain, use its public names, and reach a domain subpackage through its "
        "__init__ or a module listed in ENTRY_MODULES:\n" + "\n".join(found)
    )
