"""LeadsForge's plugins (catalog schema v2, section 5)."""

from __future__ import annotations

import re

from . import Answer, Request

_EMAIL = re.compile(r"[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+")


def finder_unanswered(request: Request | None, answer: Answer) -> bool:
    """A JSON answer from the email finder that is neither `succeeded` with an address nor
    `not_found` with a null one."""
    doc = answer.body
    if doc is None:
        return False
    if not isinstance(doc, dict) or doc.get("error") or doc.get("errors"):
        return True
    status, email = doc.get("status"), doc.get("email")
    if status == "not_found":
        return email is not None
    return status != "succeeded" or not (isinstance(email, str) and _EMAIL.fullmatch(email) is not None)
