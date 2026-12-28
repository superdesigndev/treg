"""`user_notice`: one line in a treg answer written for the person, not for the agent.

The line carries no instruction; `RULE` is the instruction, word for word in the team MCP server
instructions, the `call` description, and the skill (`tests/test_user_notice.py`).
"""
from __future__ import annotations

RULE = "When a treg answer includes `user_notice`, pass it on to the user, link included."
