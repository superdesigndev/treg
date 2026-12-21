---
title: ADR 0001 - a private extension may grant a sponsored call
status: reference
sources: []
related:
  - architecture/policy-extensions.md
---

# ADR 0001: a private extension may grant a sponsored call

## Context

Until now a policy extension could only restrict: `signup_credit` may defer a grant, `call_admission`
may refuse a call treg's money would pay for, and a failing extension falls back to treg's public
behavior. A deployment that wants to pay for some of its users' calls (a limited number a day, say, or
calls a provider sponsors) needs limits that are only useful while private, down to which endpoints are open. Published, they are a target a farm script paces
under, like any other abuse threshold.

## Decision

The deployment's private extension may grant a sponsored call, through three points in `treg.policy`
registered together (`on_sponsor`): the endpoints it opens, listed one by one in a pool per payer
(the deployment's own, or a sponsor's), how many calls a team can make now in each pool, admission of
one call, and its finish. treg keeps the parts every deployment shares public: the points and their failure
behavior, and a scope rule that bounds what any extension may open (synchronous GET or POST endpoints
served on the deployment's own keys). treg checks the list against the catalog and that rule at startup and does not start
when an id is unknown or out of scope, so a wrong list fails the deploy instead of leaving an endpoint
silently closed. The one exception is a provider with no key configured on the deployment: its
endpoints are closed with an error line at startup, so a key removed from the settings cannot stop
the paid service.

Because these points spend the deployment's money, they fail closed: a failing admission refuses with a
503. The restricting points keep
failing open. The policy API version stays 1; extensions detect the points by feature.

## Consequences

- Without an extension nothing is sponsored, so a self-hosted treg behaves exactly as before.
- An extension can now cost the deployment money. It learns what a paid call of the same request would
  hold before the call is made, and what the call really cost after it, so the cap on one call and the
  budget are the extension's.
- A sponsored call skips `call_admission`, so a team rule that must hold on both is the extension's to
  run in `sponsor_admission` as well. Both get the same `CallAdmissionContext`, with `funding`
  `sponsored` on this path, so one rule runs on both.
- A pool holds no limit: the limit can differ per team, so the extension answers it with each balance.
- `:` is reserved for call variants (`<endpoint_id>:free`), so catalog ids and team tool names cannot
  contain it.

## Alternatives rejected

- All the logic in treg, configured by environment: every self-hosted deployment would carry a feature
  it does not use, and the abuse thresholds would be public.
- A fork of treg for the deployment: it would fall behind a repository that changes daily.
- Granting through `call_admission`: a restricting point fails open, which for a grant means spending
  money without limits whenever the extension breaks.
- An extension predicate per endpoint, narrowed by the scope rule at run time: an out-of-scope or
  misspelled id deployed fine and stayed closed without anyone noticing, and opening a whole provider
  logged one warning per out-of-scope endpoint. Provider-wide opening and "all eligible" go with it.
- A scope rule that admits only a fixed price per call: it bounded the cost of one call without the
  extension's help, but closed every provider that charges per row returned, most company and people
  searches among them, so a sponsored routed call could not reach the providers a paid one uses.
