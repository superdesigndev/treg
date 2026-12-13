"""The shape of a name a team chooses for its tools, secrets and skills."""

import unicodedata

MAX_LENGTH = 128


def check_name(name: str) -> str:
    if not 1 <= len(name) <= MAX_LENGTH:
        raise ValueError(f"a name is 1-{MAX_LENGTH} characters")
    if any(unicodedata.category(c).startswith("C") for c in name):
        raise ValueError("a name cannot contain control or invisible characters")
    return name


def check_tool_name(name: str) -> str:
    """A tool is called by its name, where `<name>:<variant>` asks for a call variant."""
    check_name(name)
    if ":" in name:
        raise ValueError("a tool name cannot contain ':'")
    return name
