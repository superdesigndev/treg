"""What catalog reliability would say if a provider's 429s on treg's shared key counted.

`treg-worker catalog refusals` prints `compare`. It reads only `EndpointDayStat`, from the replica
when one is configured, and writes nothing. Its lines hold counts and rates per tool, never a team.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select

from ..domain.catalog import stats, store
from ..infra.db import read_session_maker
from ..models import EndpointDayStat
from ..timeutil import utcnow_naive


async def compare(session_factory=read_session_maker, *, now: datetime | None = None) -> list[dict]:
    """One line per tool whose score would change or that has refusals but too few decided calls for a
    score (its scores are null), one per job whose order would, then a summary.

    A job's order is `store.rerank` of its tools at equal relevance, routed tools left out: their
    place does not come from this score alone."""
    at = now or utcnow_naive()
    cat = store.load()
    async with session_factory() as db:
        rows = (await db.execute(select(
            EndpointDayStat.endpoint_id, EndpointDayStat.day, EndpointDayStat.n, EndpointDayStat.ok,
            EndpointDayStat.bad, EndpointDayStat.limited, EndpointDayStat.limited_teams,
        ).where(EndpointDayStat.day >= stats.window_days(at)))).all()
    days: dict[str, list[stats.RefusalDay]] = {}
    tallies: dict[str, stats.Tally] = {}
    for recorded, day, n, ok, bad, limited, teams in rows:
        endpoint_id = cat.id_of(recorded)
        endpoint = cat.by_id.get(endpoint_id)
        if endpoint is None or day < str(endpoint.get("observed_from") or ""):
            continue
        days.setdefault(endpoint_id, []).append(stats.RefusalDay(day, ok, bad, limited, teams))
        tallies.setdefault(endpoint_id, stats.Tally()).merge(stats.Tally(n=n, ok=ok, bad=bad))

    current = stats.publish(tallies, tallies, now=at)
    counted = {endpoint_id: stats.refusals(each, now=at) for endpoint_id, each in days.items()}
    proposed = {endpoint_id: stats.with_refusals(observed, counted[endpoint_id][1])
                for endpoint_id, observed in current.items()}

    def both(endpoint_id: str) -> dict:
        old, new = current.get(endpoint_id), proposed.get(endpoint_id)
        return {"tool": endpoint_id,
                "score": [(old or {}).get("ok_rate"), (new or {}).get("ok_rate")],
                "group": [store.reliability_band(old), store.reliability_band(new)]}

    changed = [endpoint_id for endpoint_id in current if proposed[endpoint_id] != current[endpoint_id]]
    changed.sort(key=lambda i: (proposed[i]["ok_rate"] - current[i]["ok_rate"], i))
    unscored = sorted(i for i in current if current[i]["ok_rate"] is None and counted[i][0])
    tools = [{**both(i), "refusals": counted[i][0], "refused_share": round(counted[i][1], 4)}
             for i in [*changed, *unscored]]

    jobs = []
    for job in sorted({cat.by_id[i]["capability"] for i in changed if cat.by_id[i].get("capability")}):
        members = [(ep, 1.0) for ep in cat.for_capability(job) if ep.get("kind") != "routed"]
        before, after = ([ep["id"] for ep, _ in store.rerank(members, scores, cat)]
                         for scores in (current, proposed))
        if before != after:
            jobs.append({"job": job, "tools": len(members), "first": [before[0], after[0]],
                         "moved": [{**both(i), "place": [before.index(i) + 1, place]}
                                   for place, i in enumerate(after, 1) if before[place - 1] != i]})
    return [*tools, *jobs, {
        "tools_scored": sum(o["ok_rate"] is not None for o in current.values()),
        "tools_changed": len(changed), "tools_without_score": len(unscored),
        "tools_changed_group": sum(t["group"][0] != t["group"][1] for t in tools),
        "jobs_reordered": len(jobs), "jobs_first_changed": sum(j["first"][0] != j["first"][1] for j in jobs),
        "refusal_days": len({d.day for each in days.values() for d in each
                             if d.limited and d.day >= stats.window_days(at, days=stats.REFUSAL_WINDOW_DAYS)}),
    }]
