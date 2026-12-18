from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "treg"

ADAPTERS = sorted([*(SRC / "routers").rglob("*.py"), *SRC.glob("mcp*.py")])

ORM = {"sqlmodel", "sqlalchemy"}

SESSION_PLUMBING = {"sqlalchemy.ext.asyncio", "sqlalchemy.exc"}

STILL_QUERYING = {
    "routers/activity.py",
    "routers/admin.py",
    "routers/api_keys.py",
    "routers/enterprise_sso.py",
    "routers/hub.py",
    "routers/images.py",
    "routers/orgs.py",
    "routers/resources.py",
    "routers/web.py",
}


def _builds_queries(path: Path) -> bool:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if node.module.split(".")[0] in ORM and node.module not in SESSION_PLUMBING:
                return True
        if isinstance(node, ast.Import):
            if any(alias.name.split(".")[0] in ORM for alias in node.names):
                return True
    return False


def test_only_listed_adapters_build_queries():
    querying = {str(p.relative_to(SRC)) for p in ADAPTERS if _builds_queries(p)}
    assert querying == STILL_QUERYING, (
        "New queries belong in application/ or domain/, not in an adapter. "
        f"Newly querying: {sorted(querying - STILL_QUERYING)}. "
        f"No longer querying, drop from STILL_QUERYING: {sorted(STILL_QUERYING - querying)}."
    )
