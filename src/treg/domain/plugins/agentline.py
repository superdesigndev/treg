"""AgentLine: the request shape treg's key accepts where a row's words cannot say it."""

from __future__ import annotations

from . import Request

_INBOUND_CREDIT_FIELDS = ("increase_by_usd", "idempotency_key")


def inbound_credit(request: Request) -> dict | None:
    """Treg's key only adds inbound credit: `increase_by_usd` and an optional `idempotency_key`.
    `cap_usd` would set the running total itself, which no hold can price; the amount's range is
    `reserve.money`'s own check. The row runs on treg's main account, where every team's
    idempotency keys share one namespace, so a key must start with the number's own id: the
    ownership check already ties that id to the team, and one team cannot replay another's."""
    body = request.body
    number_id = request.query.get("number_id")
    key = body.get("idempotency_key") if isinstance(body, dict) else None
    problem = None
    if not isinstance(body, dict):
        problem = "a JSON object"
    elif any(name not in _INBOUND_CREDIT_FIELDS for name in body):
        problem = "only increase_by_usd and idempotency_key"
    elif "idempotency_key" in body and not (
            isinstance(key, str) and isinstance(number_id, str) and number_id
            and key.startswith(f"{number_id}:") and len(key) <= 200):
        problem = "idempotency_key as the number id, a colon and your own purchase id (200 characters at most)"
    if problem is None:
        return None
    return {"parameter": "body", "expected": problem,
            "message": f"Adding AgentLine inbound credit on treg's key takes {problem}; the amount "
                       "you add is what you pay"}
