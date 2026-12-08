"""Wire-level tests for the shared team MCP catalog domain summary."""

from __future__ import annotations

from tests.test_mcp_directory import _rpc, paired_mcp_session
from treg import mcp

_INIT_PARAMS = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "test", "version": "1"},
}


async def test_team_mcp_wire_surfaces_share_domain_summary_and_leave_v2_unchanged(clients):
    token = clients.headers["X-Treg-Token"]
    summary = mcp._CATALOG_DOMAINS_SUMMARY

    summary_lower = summary.lower()
    for stem in ("google maps", "job listings", "e-commerce"):
        assert stem in summary_lower
    assert "shopify" not in summary_lower
    assert summary in (mcp.mcp.description or "")

    async with paired_mcp_session() as client:
        team_init = await _rpc(
            client, "initialize", _INIT_PARAMS, token=token,
            extra_headers={"User-Agent": "claude-code/2.1.335"}, path="/mcp/",
        )
        assert team_init.status_code == 200, team_init.text
        team_instr = team_init.json()["result"]["instructions"]
        assert summary in team_instr
        assert mcp._REVIEW_INSTRUCTION in team_instr

        team_tools = await _rpc(
            client, "tools/list", token=token,
            extra_headers={"User-Agent": "claude-code/2.1.335"}, path="/mcp/",
        )
        assert team_tools.status_code == 200, team_tools.text
        team_by_name = {t["name"]: t["description"] for t in team_tools.json()["result"]["tools"]}
        assert summary in team_by_name["catalog_search"]

        openai_init = await _rpc(
            client, "initialize", _INIT_PARAMS, token=token,
            extra_headers={"User-Agent": "codex-mcp-client/0.171.0"}, path="/mcp/",
        )
        assert openai_init.status_code == 200, openai_init.text
        openai_instr = openai_init.json()["result"]["instructions"]
        assert openai_instr == mcp._BASE_INSTRUCTIONS
        assert mcp._REVIEW_INSTRUCTION not in openai_instr

        v2_init = await _rpc(client, "initialize", _INIT_PARAMS, token=token, path="/mcp/v2/")
        assert v2_init.status_code == 200, v2_init.text
        assert summary not in (v2_init.json()["result"].get("instructions") or "")

        v2_tools = await _rpc(client, "tools/list", token=token, path="/mcp/v2/")
        assert v2_tools.status_code == 200, v2_tools.text
        v2_by_name = {t["name"]: t["description"] for t in v2_tools.json()["result"]["tools"]}
        assert summary not in v2_by_name["catalog_search"]
