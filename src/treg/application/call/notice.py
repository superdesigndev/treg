"""One line for the person behind a team, kept until a call can carry it (feedback.md, "User notices")."""
import json

from ... import analytics
from ...client_identity import mcp_host_of
from ...infra import kv
from .types import CallContext

SHOWN_TTL_S = 90 * 86_400


def _pending_key(org_id: int) -> str:
    return f"user-notice:{org_id}"


def _shown_key(org_id: int, notice_id: str) -> str:
    return f"user-notice-shown:{notice_id}:{org_id}"


def _claim_key(org_id: int, notice_id: str) -> str:
    return f"user-notice-claim:{notice_id}:{org_id}"


async def already_shown(org_id: int, notice_id: str) -> bool:
    return await kv.store().has_flag(_shown_key(org_id, notice_id))


async def leave(org_id: int, notice_id: str, text: str, ttl_s: int) -> bool:
    """Keep the team's next notice, replacing one still waiting; False when the store cannot answer."""
    return await kv.store().set_text(_pending_key(org_id), json.dumps({"id": notice_id, "text": text}), ttl_s)


async def withdraw(org_id: int) -> str | None:
    """Drop the waiting notice and return its id."""
    raw = await kv.store().take_text(_pending_key(org_id))
    return json.loads(raw)["id"] if raw else None


async def take(context: CallContext) -> str | None:
    """The team's waiting notice, for this answer alone: the read removes it, whichever client asked."""
    org = context.input.caller.org
    raw = await kv.store().take_text(_pending_key(org.id))
    if raw is None:
        return None
    notice = json.loads(raw)
    # Leaving an id again can cross the call that shows it: only the first claim of an id is shown.
    if not await kv.store().take(_claim_key(org.id, notice["id"]), 1, SHOWN_TTL_S):
        return None
    await kv.store().set_flag(_shown_key(org.id, notice["id"]), SHOWN_TTL_S)
    client = context.input.client
    analytics.capture(analytics.SERVER_DISTINCT_ID, "user_notice_sent", {
        "notice": notice["id"], "call_ref": context.call_ref, "client": client.name, **mcp_host_of(client),
    }, groups={"team": org.slug} if org.slug else None)
    return notice["text"]
