"""Email identity rules shared by every identity door: one canonical spelling, and which
addresses belong to machines rather than people."""

from __future__ import annotations

import re


def norm_email(email: str) -> str:
    """Canonical email identity: trimmed + lowercased. One human = one identity regardless of the
    case they type. Applied at every identity door + every invite comparison so `Bob@X.com` and
    `bob@x.com` never fork into two users / two orgs and an invite is always redeemable. A domain's
    trailing dots are the fully-qualified spelling of the same domain, so `bob@x.com.` is `bob@x.com`
    too; left in, they slip a listed domain past the blocklist's label walk."""
    email = email.strip().lower()
    local, at, domain = email.rpartition("@")
    return f"{local}@{domain.rstrip('.')}" if at and domain.rstrip(".") else email


_ATOM = r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+"
_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_PLAIN_ADDRESS = re.compile(rf"{_ATOM}(?:\.{_ATOM})*@{_LABEL}(?:\.{_LABEL})*")


def is_plain_address(email: str) -> bool:
    return _PLAIN_ADDRESS.fullmatch(email) is not None


# Machine identities are Users on an UNROUTABLE domain, which is what makes them machines rather
# than people: no login door can ever resolve one (guarded in `_find_or_create_user`) and none may
# act as a USER (guarded in `require_identity`). Everything else they inherit from Membership.
# Public demo tokens are retired, but leftover users and tokens on PUBLIC_DEMO_DOMAIN are refused
# by every resolver alongside SANDBOX_DOMAIN until those rows are removed.
PUBLIC_DEMO_DOMAIN = "public-demo.treg.local"
# NOTE: "agent" here is an IDENTITY — a coding agent / automation that calls treg. It is NOT the
# skill-directory table in `agents.py` (which answers "where does each coding agent keep its skills").
# The words collide, the concepts don't; kept apart deliberately.
AGENT_DOMAIN = "agents.treg.local"  # unroutable — an agent acts only by its token
# The landing sandbox is gone, but its visitor users and their tokens may remain in a deployment:
# every resolver refuses them (`_refuse_sandbox_visitor`) until those rows are removed.
SANDBOX_DOMAIN = "sandbox.treg.local"
# Unroutable: an agent payer acts only by a verified payment.
PAYER_DOMAIN = "payers.treg.local"


def is_agent_email(email: str) -> bool:
    return norm_email(email).endswith(f"@{AGENT_DOMAIN}")


def is_closed_visitor_email(email: str) -> bool:
    """A visitor of a sandbox or demo that is gone, whose tokens every resolver refuses."""
    return norm_email(email).endswith((f"@{SANDBOX_DOMAIN}", f"@{PUBLIC_DEMO_DOMAIN}"))


def is_machine_email(email: str) -> bool:
    """An identity minted by an admin for a machine — never a person who can sign in."""
    return is_agent_email(email) or norm_email(email).endswith(
        (f"@{PUBLIC_DEMO_DOMAIN}", f"@{PAYER_DOMAIN}")
    )
