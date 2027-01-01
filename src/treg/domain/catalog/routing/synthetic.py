"""The generated `treg.<capability>` catalog rows — never hand-written (plan §5)."""

from __future__ import annotations

from .contracts import Adapter, Contract
from .plan import bills_miss, call_fee_micro

ROUTED_KIND = "routed"
# Example values for the generated row's `test_request`, by identity key (the call template reads it).
_EXAMPLE_VALUES = {"full_name": "Patrick Collison", "first_name": "Patrick", "last_name": "Collison",
                   "domain": "stripe.com", "linkedin_url": "https://www.linkedin.com/in/patrickcollison",
                   "linkedin_handle": "patrickcollison",
                   "url": "https://example.com"}
_PLACEHOLDERS = {"array": ["…"], "object": {}}
ROUTED_PROVIDER = "treg"
# What a contract field declares that the generated row's body shows and the parameter check reads.
_DECLARED = ("type", "format", "items", "enum", "min", "max", "minLength", "maxLength", "minItems", "maxItems")


def _judges_tenants(contract) -> bool:
    """The router rules out a tenant page (`route.py::_tenant_answer`): the contract returns a
    website and can be asked for a site by its domain or website."""
    return "website" in contract.output and any({"domain", "website"} & set(v) for v in contract.identity)


def _miss_note(billing: list[str], metered: list[str], providers: int, max_usd: float) -> str:
    """`billing` names every child that can charge for a miss. `metered` ones (`bill.miss: metered`)
    charge what their answer's meter reads for it: part of the price, or nothing."""
    if not billing:
        return "a call that finds nothing is free"
    everyone, one = len(billing) == providers, len(billing) == 1
    who = "every provider" if everyone else f"{len(billing)} of {providers} providers"
    if len(metered) == len(billing):
        does = f"can also charge part of {'its' if everyone or one else 'their'} price"
    else:
        does = "also charges" if everyone or one else "also charge"
    named = "" if everyone else f" ({', '.join(billing)})"
    partly = f"; {', '.join(metered)} only part of its price" if 0 < len(metered) < len(billing) else ""
    return f"{who} {does} when nothing is found{named}{partly}; a call is capped at ${max_usd:g}"


def _placeholder(declared: object) -> object:
    types = declared if isinstance(declared, list) else [declared]
    return "…" if "string" in types else next((_PLACEHOLDERS[t] for t in types if t in _PLACEHOLDERS), "…")


def _fixed_units(adapter: Adapter) -> int:
    """The priced units an adapter asks for on every call (`cost_units: "10"`), else one."""
    units = (adapter.cost_units or "").strip()
    return int(units) if units.isdecimal() else 1


def _child_usd(ep: dict, adapter: Adapter, view: dict, table_price) -> float | None:
    """What one call the router sends this child costs, its per-call fee included. A price table is
    read at the adapter's own request; with no `table_price` it stays at its ceiling."""
    usd, units = view.get("usd"), _fixed_units(adapter)
    if usd is None:
        return None
    price = ep.get("price") or {}
    if units > 1 and price.get("table") and table_price:
        query, body = adapter.to_upstream(dict.fromkeys(adapter.accepts[0], "…"), adapter.accepts[0])
        value = table_price(ep, {"queryParams": query, "body": body})
        if value is not None:
            usd *= float(value) / float(price["fallback"]["value"])
    return round(usd * units + call_fee_micro(view) / 1_000_000, 9)


def _declared(spec: dict | None) -> dict:
    spec = spec or {"type": "string"}
    return {k: spec[k] for k in _DECLARED if k in spec}


def _best_variant(contract: Contract, kids: list[dict], adapters: dict[str, Adapter]) -> tuple[str, ...]:
    """The identity variant the MOST children accept — the example body (and the dry-run) should
    name a shape that several providers can serve, not the contract's first-listed one: people.search
    lists `{q}` first, which only exa takes, so the RUN IT line said "no provider can serve this"."""
    def _n(variant):
        keys = set(variant)
        return sum(1 for e in kids for v in (adapters[e["id"]].accepts or ()) if set(v) == keys)
    return max(contract.identity, key=lambda v: (_n(v), -len(v)))


def routed_endpoint(contract: Contract, children: list[dict], adapters: dict[str, Adapter], cost_view,
                    table_price=None) -> dict | None:
    """One row per capability with ≥ 2 verified-adapter children (one, when the contract says
    `single_provider`). Price = the children's range."""
    kids = [e for e in children if adapters.get(e["id"]) and adapters[e["id"]].verified
            and adapters[e["id"]].route and not e.get("status")]
    if len(kids) < (1 if contract.single_provider else 2):
        return None
    priced = {e["id"]: cost_view(e.get("cost"), e["provider"]) or {} for e in kids}
    usd = {e["id"]: _child_usd(e, adapters[e["id"]], priced[e["id"]], table_price) for e in kids}
    prices = sorted(p for p in usd.values() if p is not None)
    lo, hi = (prices[0], prices[-1]) if prices else (None, None)
    full_miss = {e["id"] for e in kids if bills_miss(e.get("cost"), endpoint=e)}
    metered_miss = {e["id"] for e in kids if (e.get("bill") or {}).get("miss") == "metered"}
    billed_miss = sorted(full_miss | metered_miss)
    max_usd = contract.default_max_cost_usd or 1.00
    body = {}
    for variant in contract.identity:
        for k in variant:
            body.setdefault(k, {**_declared(contract.identity_specs.get(k)), "required": False,
                                "note": "; ".join(["identity"] + ([contract.identity_notes[k]]
                                                                  if k in contract.identity_notes else []))})
    for k, spec in (contract.filters or {}).items():
        body.setdefault(k, {**_declared(spec), "required": False,
                            "note": "; ".join(["filter"]
                                              + ([f"default {spec['default']!r}"] if (spec or {}).get("default") is not None else [])
                                              + ([spec["note"]] if (spec or {}).get("note") else []))})
    if contract.required_fields:
        body["required_fields"] = {
            "type": "array", "items": {"type": "string", "enum": list(contract.required_fields)}, "required": False,
            "note": "option: only the fields the answer is useless without. A provider that cannot return them is "
                    "skipped, and an answer missing one asks up to 2 more, each billed at its own price; "
                    "_treg.missing_fields lists what the returned answer lacks"}
    cap = contract.capability
    pro_checks = cap == "people.email.find" and bool(contract.check and contract.check.accept)
    # The section its providers file under, so the platform page shows the row beside theirs.
    domains = [e["domain"] for e in children if e.get("domain")]
    return {
        "id": f"{ROUTED_PROVIDER}.{cap}",
        "provider": ROUTED_PROVIDER,
        "capability": cap,
        "platform": cap.split(".")[0],
        "domain": max(domains, key=domains.count) if domains else "routed",
        "scope": "",
        "kind": ROUTED_KIND,
        "method": "POST",
        "path": f"/{cap}",
        "name": f"routed: best of {len(kids)} providers" if len(kids) > 1 else "routed: one provider",
        "summary": contract.summary,
        "input": {"bodyType": "json", "body": body,
                  "note": ("Response: {output, raw, _treg}; X-Treg-Served-By identifies the provider. "
                           "Routing options use X-Treg-Route-* headers."
                           + (f" Derives {', '.join(sorted(contract.derive))} from the supplied fields." if contract.derive else "")
                           + (" Omit unknown URLs; placeholders such as N/A return 422 invalid_identity."
                              if any(s.get("format") == "url" for s in contract.identity_specs.values()) else "")
                           + (" When you sent a domain, _treg.domain_match says whether the hit's mailbox domain "
                              "matches it; X-Treg-Route-Domain-Match: strict keeps looking past an off-domain hit, "
                              "each attempt at its own price." if contract.advice_domain_mismatch else "")
                           + (" Where Treg Router Pro runs (the id with no suffix, on the inputs Pro covers), each hit is "
                              f"checked with {contract.check.endpoint} at that call's own price, and any completed verdict "
                              f"but {' or '.join(contract.check.accept)} asks the next provider; :flash skips that check. "
                              "Elsewhere," if pro_checks else "")
                           + (f" X-Treg-Route-Verify: true also checks a hit with {contract.check.endpoint}, "
                              "at that call's own price, in _treg.verification." if contract.check else "")
                           + (f" X-Treg-Route-Verify: strict asks the next provider when that check says "
                              f"{' or '.join(contract.check.reject)}, and is a miss when no hit passes"
                              + (", a looser bar than Pro's." if pro_checks else ".")
                              if contract.check and contract.check.reject else "")
                           + (f" X-Treg-Route-Verify: name does the same with {contract.check_name.endpoint}: is the person's name on record for it (its owner, or someone on the same plan). "
                              "Send full_name too, or it is looked up at that call's price."
                              if contract.check_name else "")
                           + (f" X-Treg-Route-Ad-Hashes: true adds the hit's {contract.ad_hashes} as LinkedIn, Meta and "
                              "Google audience-upload hashes in _treg.ad_hashes, at no extra charge." if contract.ad_hashes else "")
                           + (f" X-Treg-Route-Confirm: true counts a hit only once a second provider returns the same "
                              f"{contract.confirm}, each attempt at its own price, in _treg.confirmation."
                              if contract.confirm else "")
                           + (" X-Treg-Route-Decisive: true counts an answer only when its verdict is "
                              + " or ".join(contract.verdict_decisive) + ", asking up to two more providers (best measured "
                              "first, each at its own price), in _treg.decision." if contract.verdict_decisive else ""))},
        "test_request": {"body": {k: _EXAMPLE_VALUES.get(k, _placeholder(body[k].get("type"))) for k in _best_variant(contract, kids, adapters)}} if contract.identity else {},
        "cost": {"type": "per_success", "value": lo, "currency": "USD", "per": 1, "unit": "call",
                 "source": "inferred", "confidence": "documented", "checked": None,
                 # No single quote is honest when children bill their misses in full: a $0 floor
                 # reads as "free". Quote nothing.
                 **({"varies": True} if full_miss else {}),
                 "note": (_miss_note([i for i in billed_miss if usd[i]], [i for i in billed_miss if usd[i] and i not in full_miss],
                                     len(kids), max_usd) if lo is not None else "price unavailable")
                         + (". An answer about a company that only has a page on that domain (such as a team "
                            "page on notion.so) counts as not found but is still charged"
                            if lo is not None and _judges_tenants(contract) else "")},
        "miss_billed_by": billed_miss,
        "cost_range_usd": [lo, hi],
        "tier": "core",
        "verified": None,
        "miss": {"status": 200, "means": f"output.{contract.miss}"},
        "status": "", "status_note": "", "platform_blocked": "", "superseded_by": "",
        "docs_url": "",
        "example_file": None,
        "routed_children": [e["id"] for e in kids],
    }
