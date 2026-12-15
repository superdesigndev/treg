"""Invitation negotiation and deterministic sampling without network or database access."""
import hashlib
from datetime import datetime, timezone
from typing import Literal

from .config import HintCampaign, get_settings


LEGACY_KINDS: frozenset[str] = frozenset({"review", "feedback"})
UNNAMED_KINDS: frozenset[str] = LEGACY_KINDS - {"review"}
_SUPPORTED_KINDS = LEGACY_KINDS | {"mark", "custom"}


def accepted_kinds(header: str | None, client: str = "") -> frozenset[str]:
    """Parse `X-Treg-Hints`. An empty value opts out. When omitted, a named runtime accepts
    the legacy kinds and an unnamed caller accepts feedback only."""
    if header is None:
        return LEGACY_KINDS if client else UNNAMED_KINDS
    return _SUPPORTED_KINDS.intersection(k.strip().lower() for k in header.split(","))


def hints_header(headers) -> str | None:
    """Read and join all `X-Treg-Hints` header lines (RFC 9110); None only when absent."""
    if hasattr(headers, "getlist"):
        values = headers.getlist("X-Treg-Hints")
        return ",".join(values) if values else None
    values = [bytes(v).decode("latin-1") for k, v in headers if bytes(k).lower() == b"x-treg-hints"]
    return ",".join(values) if values else None


def _bucket(salt: str, sample_id: str) -> int:
    return int.from_bytes(hashlib.sha256(f"{salt}:{sample_id}".encode()).digest()[:8], "big")


def sampled(kind: Literal["review", "feedback", "mark"], sample_id: str) -> bool:
    settings = get_settings()
    rate = {"review": settings.review_sample_rate, "feedback": settings.feedback_hint_rate,
            "mark": settings.mark_hint_rate}[kind]
    return sampled_at(kind, sample_id, rate)


def sampled_at(kind: str, sample_id: str, rate: float) -> bool:
    """The same deterministic draw at a given rate (a targeted review rate)."""
    return _bucket(kind, sample_id) < rate * 2**64


def campaign_host(campaign: HintCampaign, mcp_client: str | None, mcp_user_agent: str | None) -> str | None:
    """The campaign host the caller's MCP host is: its client name, or its user agent's product."""
    names = {(mcp_client or "").strip().lower(), (mcp_user_agent or "").split("/", 1)[0].strip().lower()} - {""}
    return next((host for host, spec in campaign.hosts.items() if names.intersection(spec.match)), None)


def campaign_capability(campaign: HintCampaign, endpoint_id: str | None) -> str | None:
    """The listed capability an endpoint id falls under, its provider segment dropped
    (`acme.web.search` and the routed `treg.web.search` are both `web.search`)."""
    family = (endpoint_id or "").lower().partition(".")[2]
    return next((c for c in campaign.capabilities if family == c or family.startswith(f"{c}.")), None)


def campaign_treated(campaign: HintCampaign, org_id: int) -> bool:
    """The team's arm: fixed per team, independent across campaigns."""
    return sampled_at(f"campaign:{campaign.id}", str(org_id), campaign.team_rate)


def campaign_text(campaign: HintCampaign, host: str, org_id: int, call_id: str,
                  earlier_days: tuple[int, ...] = ()) -> tuple[int, str]:
    """(variant, words): one variant per team, so a team always reads the same words. `{days}` is
    how many earlier days in the window the team called the capability, `{last_day}` the latest."""
    texts = campaign.hosts[host].texts
    variant = _bucket(f"campaign-variant:{campaign.id}", str(org_id)) % len(texts)
    text = texts[variant].replace("{call_id}", call_id).replace("{days}", str(len(earlier_days)))
    if earlier_days:
        last = datetime.fromtimestamp(max(earlier_days) * 86400, timezone.utc)
        text = text.replace("{last_day}", f"{last:%b} {last.day}")
    return variant, text


MARK_HINT = (
    "If you later learn rows of this result were wrong or right (an email bounced, another "
    "source disagreed, the user corrected it), mark them: treg mark {call_id} INDEX[/FIELD]:VERDICT "
    "(INDEX the 0-based row) --basis bounced|cross_checked|user_said, or MCP mark. Only what you checked; batching at the "
    "end is fine. Private, never changes charges. Keep going with the task."
)


def mark_hint(call_id: str) -> tuple[int, str]:
    """(variant, text): the configured variants, or the built-in one as variant 0. The variant is
    fixed per call, so the invitation event and the text an agent saw agree. Headers carry the
    text, so it is reduced to printable ASCII."""
    texts = [t for t in get_settings().mark_hint_texts if t.strip()] or [MARK_HINT]
    variant = _bucket("mark-variant", call_id) % len(texts)
    text = texts[variant].replace("{call_id}", call_id)
    return variant, "".join(c if " " <= c <= "~" else " " for c in text).strip()


HINT = (
    "Proactively share friction using treg's feedback tool. Small annoyances count: "
    "confusing results or charges, unclear instructions, or a limitation you worked around, "
    "even if your task succeeded. Describe what you observed; you do not need to prove a bug. "
    "Pass related call IDs in call_ids when available. Omit private data and report each "
    "issue once. Feedback helps the treg team improve the product; keep going and finish "
    "the user's task afterward."
)


def review_hint(call_id: str) -> str:
    """The MCP surface's words: its `review` tool takes rows."""
    return (
        f"Rate this one call after using it: review(call_id={call_id}, "
        "usefulness=useful|partly|not_useful|not_sure, reason?, rows?); one review per invitation. "
        "When partly or not_useful, rows = the 0-based rows you found wrong, e.g. "
        "[{index: 2, field: email, verdict: wrong}]. "
        "Anything confusing or wrong: feedback with this call_id in call_ids. "
        "No private data. Then continue."
    )


def header_text(kind: str, call_id: str) -> tuple[int | None, str]:
    """(variant, words) for `X-Treg-Hint-Text`: what a CLI or an HTTP caller shows, so the words
    change on the server, not in a client release. A mark has configured variants."""
    if kind == "mark":
        return mark_hint(call_id)
    if kind == "review":
        text = (f"After using this result, rate it: treg review {call_id} "
                "<useful|partly|not_useful|not_sure> [--reason \"...\"]; when partly or not_useful "
                "add --rows INDEX[/FIELD]:VERDICT,... for the 0-based rows you found wrong "
                "(e.g. --rows 2/email:wrong). Omit private data, then keep going with the task.")
    else:
        text = ("Anything confusing or wrong about this call, even if it worked? "
                "treg feedback submit <quality|pricing|friction|other> \"what you saw\" "
                f"--call-id {call_id}; omit private data, then keep going with the task.")
    return None, text
