"""Which public skill a search names beside its tools.

A search may come with its caller's `task`, one sentence on the whole job. The judge reads it to
pick a skill, and the search's `SearchLog` row keeps it. No event or log line may carry it.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from ..config import get_settings
from ..domain.public_skills import Skill, match
from ..infra import judge
from . import catalog_search, public_skills

log = logging.getLogger("treg.public_skills")

TASK_MAX_CHARS = 500
RATE_NS = "public_skill_task"
FITS_MIN = 0.7
_FITS = ("An agent described its whole job in `task`. The written steps in skill `{name}` would help it "
         "do that job.")
_CRITERIA = {
    "true": "The task is the job this skill does, or clearly the opening step of that job.",
    "false": "The task is one lookup or one piece of data that many different jobs could need, or it is another job.",
}


@dataclass(frozen=True)
class Suggestion:
    skill: Skill | None = None
    by: str | None = None       # query | judge | task_words: what the choice was made from; None = not looked for
    task_given: bool = False
    judged: str | None = None   # the skill the judge scored highest, whether or not it was the choice
    fit: float | None = None

    def properties(self) -> dict[str, str | float | bool | None]:
        return {"skill_matched": self.skill.name if self.skill else None, "skill_by": self.by,
                "task_given": self.task_given, "skill_judged": self.judged, "skill_fit": self.fit}


@asynccontextmanager
async def suggesting(query: str, task: str | None, *, plain: bool, by_task: bool,
                     identify: catalog_search.Identify, client_ip: str | None) -> AsyncIterator[asyncio.Task[Suggestion]]:
    """`suggest`, running beside the block. Await the task in the block, once the tools are found.
    A search that is not `plain` (one that filters or sorts) names no skill."""
    running = asyncio.create_task(suggest(query, task, plain=plain, by_task=by_task, identify=identify,
                                          client_ip=client_ip))
    try:
        yield running
    finally:
        running.cancel()


async def suggest(query: str, task: str | None, *, plain: bool, by_task: bool,
                  identify: catalog_search.Identify, client_ip: str | None) -> Suggestion:
    """The one skill to name beside a search. `by_task` lets the judge pick it from a `task`: its "none
    fits" is final, and one that does not answer leaves the choice to the publishers' phrases. Without
    `by_task` the query's words pick, and what the judge made of the task is only reported. A team that
    turned the public skills off gets no suggestion, and its task is not sent to the judge."""
    skills = {skill.name: skill for skill in public_skills.listed() if skill.searchable}
    if not plain or not skills:
        return Suggestion()
    task = " ".join((task or "").split())[:TASK_MAX_CHARS]
    if not task and match(query, skills.values()) is None:
        return Suggestion(None, "query")
    try:
        org_id, email = await identify()
        if await public_skills.turned_off(org_id):
            return Suggestion()
    except Exception as exc:  # noqa: BLE001 - a suggestion never fails the search it rides on
        log.warning("event=public_skill_not_checked error=%s", type(exc).__name__)
        return Suggestion()
    if not task:
        return Suggestion(match(query, skills.values()), "query")
    fits = None
    try:
        async with asyncio.timeout(float(get_settings().typesafe_timeout_s)):
            fits = await _judged(task, skills, catalog_search.judge_cap_key(org_id, email, client_ip))
    except Exception as exc:  # noqa: BLE001 - a suggestion never fails the search it rides on
        log.warning("event=public_skill_not_judged error=%s", type(exc).__name__)
    best = max(fits, key=fits.__getitem__) if fits else None
    fit = fits[best] if best else None
    if not by_task:
        picked, by = match(query, skills.values()), "query"
    elif best is None:
        picked, by = match(task, skills.values(), miss_one=True), "task_words"
    else:
        picked, by = skills[best] if fit >= FITS_MIN else None, "judge"
    return Suggestion(picked, by, True, best, fit)


async def _judged(task: str, skills: dict[str, Skill], caller: str) -> dict[str, float] | None:
    settings = get_settings()
    if not settings.typesafe_api_key:
        return None
    if not await catalog_search.judge_cap(caller, ns=RATE_NS):
        return None
    state = {"task": task, "skills": {name: {"title": s.title, "result": s.summary, "use_when": s.description[:600]}
                                      for name, s in skills.items()}}
    questions = {name: {"type": "noul", "instructions": _FITS.format(name=name), "criteria": _CRITERIA}
                 for name in skills}
    reply = await judge.ask(state, questions, api_key=settings.typesafe_api_key, model=settings.typesafe_model,
                            url=settings.typesafe_url, timeout_s=float(settings.typesafe_timeout_s))
    if reply.answers is None:
        return None
    return {name: float(reply.answers[name]["noul"]) for name in skills}
