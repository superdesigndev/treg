"""Which team-level control applies to which way into a call, decided once, here.

Each control still runs where it runs today (they run at different stages, on different inputs, and
some hold a slot that is given back later); its call site asks `enforces(control, entry)` instead of
testing the entry itself, with the entry taken once per call (`entry_of`). `tests/test_call_controls.py`
makes a real call through every entry with every control set, and checks each cell.

A cell is `ENFORCE` (this entry runs the control), `SKIP` (it does not, on purpose), `PARENT` (the
call this one runs under ran it, so this one does not run it again) or `UNREACHABLE` (this entry never
meets what the control is about; the pair test shows how).

Not team-level controls, so not in the table:
- Provider pause and capacity (`TREG_PAUSED_PROVIDERS`, capacity marks, overflow routes, smoothing):
  they protect treg's own account at a provider, the same whichever team calls.
- Funding: the balance, the allowance, the trial, the spend caps of the team, a member, a tag or an
  end user, and the sponsor's own admission: they decide who pays and how much.
- Backpressure on reserves: it protects the database from a burst, whatever the team set.
- The hub's runs per team (`hub.limits`): a fixed fairness bound, the same for every team.
- The people opt-out (suppression), with its answer check and its pause after paid refusals: it is
  about the people a request or an answer names, on every team.
- The caller's own cost ceiling (`X-Treg-Max-Cost`): the caller's choice for one call.
- The public skills opt-out (`Org.public_skills_disabled`): it decides what a search names and what
  `get` reads, never a call.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .types import CallInput


class Entry(Enum):
    HTTP = "http"                              # `/call/` and `/table/` (`run.run_call`)
    MCP = "mcp"                                # team `/mcp/` tools: call, call_media, task_status
    SPONSORED = "sponsored"                    # `<id>:free`, forwarded to the sponsored service
    ROUTED_CHILD = "routed_child"              # one candidate (or its poll) of a `treg.<capability>` call
    OWN_KEY_FALLBACK = "own_key_fallback"      # the `{call_ref}:fallback` child on treg's key
    HUB_STEP = "hub_step"                      # one step of a hub tool's run
    ARENA_LEG = "arena_leg"                    # one leg of an arena run (enrich and web arena)
    PROVIDER_RESOURCES = "provider_resources"  # the provider read behind `/orgs/{id}/provider-resources`


class Control(Enum):
    ORG_PAUSE = "org_pause"
    ORG_CONCURRENCY = "org_concurrency"
    ORG_RATE = "org_rate"
    SUSPENDED_ORG = "suspended_org"
    SUSPENDED_USER = "suspended_user"
    ON_GATEWAY = "on_gateway"
    SSO_REQUIRED = "sso_required"
    TOOL_ACCESS = "tool_access"
    DENY_RULES = "deny_rules"
    MEMBER_DAILY_CAP = "member_daily_cap"
    CAPABILITY_PIN = "capability_pin"
    ORG_ENDPOINT_QUOTA = "org_endpoint_quota"
    CALL_ADMISSION = "call_admission"
    END_USER = "end_user"
    TAGS = "tags"
    OVERFLOW_OPT_OUT = "overflow_opt_out"
    OWN_KEY_FALLBACK_OPT_OUT = "own_key_fallback_opt_out"
    ARCHIVE_OPT_OUT = "archive_opt_out"


class Cell(Enum):
    ENFORCE = "enforce"
    SKIP = "skip"
    PARENT = "parent"
    UNREACHABLE = "unreachable"


@dataclass(frozen=True)
class Rule:
    cell: Cell
    why: str


E, S, P, U = Cell.ENFORCE, Cell.SKIP, Cell.PARENT, Cell.UNREACHABLE


def _row(**cells: tuple[Cell, str]) -> dict[Entry, Rule]:
    return {Entry(name): Rule(*cell) for name, cell in cells.items()}


_ROUTER = "the router runs it before the call does anything"
_ROUTE = "the route the request came in on refuses it"
_EVERY_CALL = "every call runs it, on what that call resolved to"

TABLE: dict[Control, dict[Entry, Rule]] = {
    Control.ORG_PAUSE: _row(
        http=(E, _ROUTER),
        mcp=(E, "the tool makes the call as a `/call/` request"),
        sponsored=(E, "the operator's switch for a team holds whoever pays"),
        routed_child=(P, "the routed call was let through"),
        own_key_fallback=(P, "the call that fell back was let through"),
        hub_step=(P, "the hub tool's call was let through"),
        arena_leg=(S, "the run calls `execute_call` itself, past the router"),
        provider_resources=(S, "the read calls `execute_call` itself, past the router"),
    ),
    Control.ORG_CONCURRENCY: _row(
        http=(E, _ROUTER),
        mcp=(E, "the tool makes the call as a `/call/` request"),
        sponsored=(S, "the policy extension counts sponsored calls in its own store"),
        routed_child=(P, "the routed call holds the team's slot while its children run"),
        own_key_fallback=(P, "the call that fell back holds the slot"),
        hub_step=(P, "the hub tool's call holds the slot"),
        arena_leg=(S, "the run calls `execute_call` itself, past the router"),
        provider_resources=(S, "the read calls `execute_call` itself, past the router"),
    ),
    Control.ORG_RATE: _row(
        http=(E, _ROUTER),
        mcp=(E, "the tool makes the call as a `/call/` request"),
        sponsored=(S, "the policy extension counts sponsored calls in its own store"),
        routed_child=(P, "the routed call was counted once"),
        own_key_fallback=(P, "the call that fell back was counted once"),
        hub_step=(P, "the hub tool's call was counted once"),
        arena_leg=(S, "the run calls `execute_call` itself, past the router"),
        provider_resources=(S, "the read calls `execute_call` itself, past the router"),
    ),
    Control.SUSPENDED_ORG: _row(
        http=(E, _ROUTE),
        mcp=(E, "the MCP session refuses the token"),
        sponsored=(E, "the sponsored service reads the caller the way the route does"),
        routed_child=(P, _ROUTE),
        own_key_fallback=(P, _ROUTE),
        hub_step=(P, _ROUTE),
        arena_leg=(P, "the routes that plan and start a run refuse it"),
        provider_resources=(P, _ROUTE),
    ),
    Control.SUSPENDED_USER: _row(
        http=(E, _ROUTE),
        mcp=(E, "the MCP session refuses the token"),
        sponsored=(E, "the sponsored service reads the caller the way the route does"),
        routed_child=(P, _ROUTE),
        own_key_fallback=(P, _ROUTE),
        hub_step=(P, _ROUTE),
        arena_leg=(P, "the routes that plan and start a run refuse it"),
        provider_resources=(P, _ROUTE),
    ),
    # A gateway spends the team's balance, so no call may run here, whoever starts it.
    Control.ON_GATEWAY: _row(**{entry.value: (E, "`execute_call` refuses it first") for entry in Entry}),
    Control.SSO_REQUIRED: _row(
        http=(E, _ROUTE),
        mcp=(E, "the MCP session refuses the token"),
        sponsored=(E, "the sponsored service reads the caller the way the route does"),
        routed_child=(P, _ROUTE),
        own_key_fallback=(P, _ROUTE),
        hub_step=(P, _ROUTE),
        arena_leg=(P, "the routes that plan and start a run refuse it"),
        provider_resources=(P, _ROUTE),
    ),
    Control.TOOL_ACCESS: _row(
        http=(E, _EVERY_CALL),
        mcp=(E, _EVERY_CALL),
        sponsored=(E, "the member may not use a tool they may not use, whoever pays"),
        routed_child=(E, "catalog access may come from the route. Own tools still require their name and project"),
        own_key_fallback=(E, _EVERY_CALL),
        hub_step=(E, "a hub tool reaches only the tools its caller may use"),
        arena_leg=(E, _EVERY_CALL),
        provider_resources=(E, _EVERY_CALL),
    ),
    Control.DENY_RULES: _row(
        http=(E, "deny rules hold on the resolved upstream, however the call reached it"),
        mcp=(E, "deny rules hold on the resolved upstream, however the call reached it"),
        sponsored=(E, "the team's deny rules hold whoever pays"),
        routed_child=(E, "the rule is on the host the candidate reaches"),
        own_key_fallback=(E, "the second call reaches the host again"),
        hub_step=(E, "the rule is on the host the step reaches"),
        arena_leg=(E, "the rule is on the host the leg reaches"),
        provider_resources=(E, "the rule is on the host the read reaches"),
    ),
    Control.MEMBER_DAILY_CAP: _row(
        http=(E, "each call takes one of the member's calls for the day"),
        mcp=(E, "each call takes one of the member's calls for the day"),
        sponsored=(S, "a :free call is not recorded; the policy extension limits these calls"),
        routed_child=(E, "the routed call takes none; each candidate takes one"),
        own_key_fallback=(E, "the second call takes one of its own"),
        hub_step=(E, "each step takes one"),
        arena_leg=(E, "each leg takes one"),
        provider_resources=(E, "the read takes one"),
    ),
    Control.CAPABILITY_PIN: _row(
        http=(E, "a call to another provider for a pinned job is refused"),
        mcp=(E, "a call to another provider for a pinned job is refused"),
        sponsored=(E, "team policy holds whoever pays, as tool access and deny rules do on :free"),
        routed_child=(E, "a candidate the pin excludes is refused and the route moves on"),
        own_key_fallback=(E, "the second call resolves the same endpoint again"),
        hub_step=(E, "a step to another provider for a pinned job is refused"),
        arena_leg=(E, "a leg to another provider for a pinned job is refused"),
        provider_resources=(U, "a read's job has no other provider, so it cannot be pinned elsewhere"),
    ),
    Control.ORG_ENDPOINT_QUOTA: _row(
        http=(E, "taken when the call is about to reach the provider"),
        mcp=(E, "taken when the call is about to reach the provider"),
        sponsored=(E, "an operator's allowance for the team holds whoever pays"),
        routed_child=(E, "the allowance is per endpoint, and the candidate's is the one it uses"),
        own_key_fallback=(E, "the second call reaches the provider again"),
        hub_step=(E, "the step reaches the provider"),
        arena_leg=(E, "the leg reaches the provider"),
        provider_resources=(E, "the read reaches the provider"),
    ),
    Control.CALL_ADMISSION: _row(
        http=(E, "asked before a metered call spends on treg's key"),
        mcp=(E, "asked before a metered call spends on treg's key"),
        sponsored=(S, "the sponsor's admission decides in its place"),
        routed_child=(E, "each candidate on treg's key is asked"),
        own_key_fallback=(E, "the second call runs on treg's key"),
        hub_step=(E, "each metered step is asked"),
        arena_leg=(E, "each metered leg is asked"),
        provider_resources=(U, "the read runs on the team's own key only, so it is never metered"),
    ),
    Control.END_USER: _row(
        http=(E, "a call for an end user takes one of their calls for the day"),
        mcp=(E, "a call for an end user takes one of their calls for the day"),
        sponsored=(U, "a :free call for an end user is refused as unsupported"),
        routed_child=(P, "the routed call took the end user's call"),
        own_key_fallback=(P, "the call that fell back took the end user's call"),
        hub_step=(U, "a hub tool is never run for an end user"),
        arena_leg=(U, "a run is the team's own, never for an end user"),
        provider_resources=(U, "the read is the team's own, never for an end user"),
    ),
    Control.TAGS: _row(
        http=(E, "a blocked tag refuses the call"),
        mcp=(E, "a blocked tag refuses the call"),
        sponsored=(U, "a tagged :free call is refused as unsupported"),
        routed_child=(E, "each candidate carries the call's tags"),
        own_key_fallback=(E, "the second call carries the call's tags"),
        hub_step=(E, "each step carries the call's tags"),
        arena_leg=(E, "each leg carries the member's pinned tags"),
        provider_resources=(E, "the read carries the member's pinned tags"),
    ),
    Control.OVERFLOW_OPT_OUT: _row(
        http=(E, "treg never sends the team's call to an aggregator once it opted out"),
        mcp=(E, "treg never sends the team's call to an aggregator once it opted out"),
        sponsored=(U, "a :free call never overflows"),
        routed_child=(E, "a candidate never overflows for a team that opted out"),
        own_key_fallback=(E, "the second call never overflows for a team that opted out"),
        hub_step=(E, "a step never overflows for a team that opted out"),
        arena_leg=(U, "a run never overflows: it compares the providers themselves"),
        provider_resources=(U, "the read runs on the team's own key only"),
    ),
    Control.OWN_KEY_FALLBACK_OPT_OUT: _row(
        http=(E, "a team that opted out keeps its own key's answer"),
        mcp=(E, "a team that opted out keeps its own key's answer"),
        sponsored=(U, "a :free call never runs on the team's key"),
        routed_child=(U, "a candidate never falls back: the route tries the next one"),
        own_key_fallback=(P, "the call that would fall back reads the opt-out"),
        hub_step=(U, "a step never falls back"),
        arena_leg=(E, "a leg on the team's own key falls back like a `/call/` request"),
        provider_resources=(U, "the read never falls back"),
    ),
    Control.ARCHIVE_OPT_OUT: _row(
        http=(E, _EVERY_CALL),
        mcp=(E, _EVERY_CALL),
        sponsored=(U, "the archive is off for :free calls"),
        routed_child=(E, _EVERY_CALL),
        own_key_fallback=(E, _EVERY_CALL),
        hub_step=(E, _EVERY_CALL),
        arena_leg=(E, _EVERY_CALL),
        provider_resources=(E, _EVERY_CALL),
    ),
}


def rule(control: Control, entry: Entry) -> Rule | None:
    return TABLE.get(control, {}).get(entry)


def enforces(control: Control, entry: Entry) -> bool:
    """Whether a call through `entry` runs `control` itself. An unreachable or missing pair runs it
    too, so it is enforced until the table says otherwise."""
    found = rule(control, entry)
    return found is None or found.cell in (Cell.ENFORCE, Cell.UNREACHABLE)


def entry_of(call: CallInput) -> Entry:
    """The entry a call came through, as far as `execute_call` can tell. The MCP tools, an arena leg
    and a provider read reach it as roots, like a `/call/` request: `HTTP` (their columns agree
    with it on every control `execute_call` runs, which the pair test checks)."""
    if call.sponsored is not None:
        return Entry.SPONSORED
    if call.own_key_fallback:
        return Entry.OWN_KEY_FALLBACK
    if call.routed_child:
        return Entry.ROUTED_CHILD
    if call.child_of is not None:
        return Entry.HUB_STEP
    return Entry.HTTP
