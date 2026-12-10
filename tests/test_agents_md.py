from pathlib import Path

AGENTS_MD = Path(__file__).resolve().parent.parent / "AGENTS.md"
MAX_CHARS = 24_000


def test_agents_md_holds_invariants_not_their_details():
    size = len(AGENTS_MD.read_text(encoding="utf-8"))
    assert size <= MAX_CHARS, (
        f"AGENTS.md is {size} chars, over its {MAX_CHARS} budget; every agent session reads it "
        "whole. Move bounds, headers, switches and per-subsystem detail into the docs/context "
        "fragment and keep only the invariant here."
    )
