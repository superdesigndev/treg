"""Tests for the shared team MCP catalog domain summary."""

from __future__ import annotations

from tests.test_mcp import MCP_HEADERS, mcp_session
from treg import mcp

_REQUIRED_ANCHORS = (
    "seo and serp",
    "backlinks",
    "google maps",
    "local places/reviews",
    "social",
    "people/company enrichment",
    "jobs",
    "e-commerce",
    "amazon",
    "ebay",
    "shopify",
    "ads",
    "scraping",
    "image and video generation",
    "voice",
)


def _tool_description(server, name: str) -> str:
    tools = {t.name: t.description or "" for t in server._tool_manager.list_tools()}
    return tools[name]


def test_team_mcp_surfaces_share_catalog_domain_summary():
    summary = mcp._CATALOG_DOMAINS_SUMMARY
    search_desc = _tool_description(mcp.mcp, "catalog_search")

    assert summary in mcp._BASE_INSTRUCTIONS
    assert summary in (mcp.mcp.description or "")
    assert summary in search_desc

    summary_lower = summary.lower()
    for anchor in _REQUIRED_ANCHORS:
        assert anchor in summary_lower, f"missing expected anchor {anchor!r}"


def test_directory_mcp_surface_unchanged_by_team_summary():
    dir_instr = mcp.directory_mcp.instructions or ""
    dir_search_desc = _tool_description(mcp.directory_mcp, "catalog_search")

    assert mcp._CATALOG_DOMAINS_SUMMARY not in dir_instr
    assert mcp._CATALOG_DOMAINS_SUMMARY not in dir_search_desc


async def test_initialize_delivers_updated_summary_to_standard_and_openai_clients(clients):
    token = clients.headers["X-Treg-Token"]
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }

    async with mcp_session(clients) as client:
        std = await client.post(
            "http://localhost/mcp/",
            headers={**MCP_HEADERS, "Authorization": f"Bearer {token}", "User-Agent": "claude-code/2.1.335"},
            json=body,
        )
        assert std.status_code == 200, std.text
        std_instr = std.json()["result"]["instructions"]
        assert mcp._CATALOG_DOMAINS_SUMMARY in std_instr
        assert mcp._REVIEW_INSTRUCTION in std_instr

        openai = await client.post(
            "http://localhost/mcp/",
            headers={**MCP_HEADERS, "Authorization": f"Bearer {token}", "User-Agent": "codex-mcp-client/0.171.0"},
            json=body,
        )
        assert openai.status_code == 200, openai.text
        openai_instr = openai.json()["result"]["instructions"]
        assert openai_instr == mcp._BASE_INSTRUCTIONS
        assert mcp._REVIEW_INSTRUCTION not in openai_instr
