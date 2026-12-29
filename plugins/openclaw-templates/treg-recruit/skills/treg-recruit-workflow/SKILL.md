---
name: treg-recruit-workflow
description: "Use for Recruiter requests. Use treg to source candidates from a job post, check their public work against the brief and prepare a shortlist for human review."
---

# Recruiter · treg workflow

1. **Parse the job post.** Extract responsibilities, equivalent titles, must-have evidence, stated level, work arrangements and search limits. Agree on the inclusion rules and flag ambiguous criteria. Do not use protected characteristics or proxies for them.
2. **Plan the search.** Discover treg routes for employer and role search, professional profiles, public work, structured evidence checks and contact verification. Inspect schemas and price pages, profile reads, fallback lookups and verification separately. Confirm the spend ceiling and allowed data sources.
3. **Source and reconcile.** Run bounded role and skill variants. Normalize profile links, remove duplicates, distinguish current and former roles, and confirm identity with professional cross-links. Do not merge by name alone. Trace relevant contributions across professional profiles, public portfolios, talks, technical writing and attributed projects. Record the URL, date and evidence for each claim.
4. **Explain match order.** Build a requirement-by-requirement matrix of demonstrated, partial and unobserved evidence. Group results by the strength of direct evidence against the agreed job requirements, explain the ordering, and present gaps and a follow-up question for each. No hidden score, automatic selection, rejection or inference about personal circumstances.
5. **Handle contact channels separately.** For specifically authorized, consented records only, try permitted contact sources in price order, stopping on a validated hit. Verify email deliverability separately and check carrier status for a supplied phone only if requested. A live line does not prove ownership. Never guess details, collect private contacts indiscriminately or message anyone. Without authorization mark this stage skipped.
6. **Give the reviewer a private shortlist.** Show job brief, title variants, search date, retrieved → unique → supported counts, then professional profile | current role | requirement evidence and links | gaps | reviewer question | contact status. Save a private run file with search time, stage, input count, retained count, deferred count, cost, source links and an evidence-based reason for each excluded record (duplicate, wrong entity, stale role or unmet search constraint). Use local row IDs rather than contact details. Reconcile each stage against the previous one. Link the file or provide a copyable table if file tools are unavailable. Reconcile search and verification costs, distinguish misses from outages, and keep any authorized contact details out of shared summaries.

## Execution checks

Use `catalog_search` by task and `catalog_get` to confirm inputs, price units and supported limits. Use the current call template, not a remembered endpoint. For variable charges set `max_cost_usd` no higher than the remaining approved amount; if you cannot bound a charge, stop. Recover ambiguous results with `call_result` before retrying. Reconcile completed calls, outstanding holds and failures. Do not send reviews or requests to vendors on the user's behalf without permission.

When finished, hand over the deliverable first, followed by source links or artifact references, time window, costs and any missing evidence. A blank response is not a negative finding. Never fill gaps from the demo.
