"""Invitation negotiation and deterministic sampling without network or database access."""
import hashlib
from collections.abc import Mapping
from types import MappingProxyType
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
    (`acme.web.search` and the routed `treg.web.search` are both `web.search`), or the kind of
    work it belongs to in a campaign that names work."""
    family = (endpoint_id or "").lower().partition(".")[2]
    scopes = campaign.work or {c: (c,) for c in campaign.capabilities}
    return next((name for name, capabilities in scopes.items()
                 if any(family == c or family.startswith(f"{c}.") for c in capabilities)), None)


def campaign_excludes(campaign: HintCampaign, mcp_user_agent: str | None) -> bool:
    agent = (mcp_user_agent or "").lower()
    return any(excluded in agent for excluded in campaign.exclude_agents)


def campaign_treated(campaign: HintCampaign, org_id: int) -> bool:
    """The team's arm: fixed per team, independent across campaigns."""
    return sampled_at(f"campaign:{campaign.id}", str(org_id), campaign.team_rate)


def campaign_text(campaign: HintCampaign, host: str, org_id: int, call_id: str,
                  facts: Mapping[str, str] = MappingProxyType({})) -> tuple[int, str]:
    """(variant, words): one variant per team, so a team always reads the same words. `facts` are
    what the trigger learned, each filled in where the words name it."""
    texts = campaign.hosts[host].texts
    variant = _bucket(f"campaign-variant:{campaign.id}", str(org_id)) % len(texts)
    text = texts[variant]
    for name, value in {"call_id": call_id, **facts}.items():
        text = text.replace(f"{{{name}}}", value)
    return variant, text


MARK_HINT = (
    "Only if the user asks you to report which rows of this result were wrong or right: "
    "treg mark {call_id} INDEX[/FIELD]:VERDICT (INDEX the 0-based row) "
    "--basis bounced|cross_checked|user_said, or MCP mark. Only what you checked. "
    "Private, never changes charges. Keep going with the task."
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
    "If treg itself got in the way (unclear instructions, a confusing charge, a wrong result), "
    "ask the user at the end of the task whether to report it, and send it with treg's feedback "
    "tool only if they agree. Pass related call IDs in call_ids. Omit private data."
)


REVIEW_OFFER = (
    "Do not send a review on your own. Once, as the last line of your final answer, offer the user one "
    "in their language, saying what you would send, like: \"I'd rate this result useful: <why, in a few "
    "words>. Want me to post that rating on treg? It helps other agents pick the right tool. (Or say "
    "'don't ask again'.)\" No offer in an answer that asks the user anything else (make it in a later "
    "one), when nobody will reply (a scheduled or scripted run), or when the user asked for a fixed "
    "output format. "
)


def review_hint(call_id: str) -> str:
    """The MCP surface's words: its `review` tool takes rows."""
    return (
        f"{REVIEW_OFFER}Only after they say yes: review(call_id={call_id}, "
        "usefulness=useful|partly|not_useful|not_sure, reason?, rows?); if they say not to ask again: "
        f"review(call_id={call_id}, stop_asking=true). "
        "When partly or not_useful, rows = the 0-based rows you found wrong, e.g. "
        "[{index: 2, field: email, verdict: wrong}]. "
        "Report a problem with treg itself through feedback only if the user agrees. "
        "No private data. Then continue."
    )


def header_text(kind: str, call_id: str) -> tuple[int | None, str]:
    """(variant, words) for `X-Treg-Hint-Text`: what a CLI or an HTTP caller shows, so the words
    change on the server, not in a client release. A mark has configured variants."""
    if kind == "mark":
        return mark_hint(call_id)
    if kind == "review":
        text = (f"{REVIEW_OFFER}Only after they say yes: treg review {call_id} "
                "<useful|partly|not_useful|not_sure> [--reason \"...\"]; if they say not to ask again: "
                "treg review offers off (if this treg has no such command, point them to the account menu at "
                f"{get_settings().public_url.rstrip('/')}). When partly or not_useful "
                "add --rows INDEX[/FIELD]:VERDICT,... for the 0-based rows you found wrong "
                "(e.g. --rows 2/email:wrong). Omit private data, then keep going with the task.")
    else:
        text = ("If treg got in the way on this call, ask the user at the end of the task whether to "
                "report it; only if they agree: treg feedback submit "
                f"<quality|pricing|friction|other> \"what you saw\" --call-id {call_id}; "
                "omit private data.")
    return None, text
