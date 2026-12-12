"""MCP reaches treg's rules through the functions its HTTP routes call, never through a request to
treg's own HTTP API: such a request's headers would speak for the caller."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

_SRC = Path(__file__).parents[1] / "src" / "treg"


@pytest.mark.parametrize("module", ["mcp.py", "mcp_calls.py"])
def test_mcp_sends_no_request_to_treg_s_own_app(module):
    tree = ast.parse((_SRC / module).read_text())
    named = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)} | {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} | {
        alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
    assert not named & {"ASGITransport", "TestClient"}
