"""The public skills a deployment lists, held in memory on each worker.

`public_skills_url` names a skill site's index. `keep_fresh` rereads it and downloads the SKILL.md
of each skill whose version moved, so a search or a `get` never waits on the site. A failed read
keeps the last copy; one that succeeds is the truth, an empty list included.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from urllib.parse import urljoin, urlsplit

import httpx
from sqlalchemy import select

from ..config import get_settings
from ..domain import public_skills as domain
from ..domain.public_skills import Skill
from ..infra.db import session_maker
from ..models import Org

log = logging.getLogger("treg.public_skills")
REFRESH_S = 60.0
TIMEOUT_S = 10.0
WARM_S = 5.0

_skills: dict[str, Skill] = {}


def enabled() -> bool:
    return bool(get_settings().public_skills_url)


def listed() -> list[Skill]:
    return list(_skills.values())


def shelf_url() -> str:
    """The page that shows the skills, or "" while there are none to show."""
    return urljoin(get_settings().public_skills_url, ".").rstrip("/") if _skills else ""


def named(name: str) -> Skill | None:
    return _skills.get(name)


async def turned_off(org_id: int | None) -> bool:
    """Whether this team's admin turned the public skills off."""
    if org_id is None:
        return False
    async with session_maker() as db:
        return bool(await db.scalar(select(Org.public_skills_disabled).where(Org.id == org_id)))


def reset(*skills: Skill) -> None:
    global _skills
    _skills = {skill.name: skill for skill in skills}


async def refresh(client: httpx.AsyncClient) -> None:
    source = get_settings().public_skills_url
    answer = await client.get(source)
    answer.raise_for_status()
    fresh = await asyncio.gather(*(_load(client, source, row) for row in answer.json()["skills"]))
    reset(*(skill for skill in fresh if skill is not None))


async def _load(client: httpx.AsyncClient, source: str, row: dict) -> Skill | None:
    name = row.get("name") if isinstance(row, dict) else None
    held = _skills.get(name) if isinstance(name, str) else None
    try:
        skill = domain.parse(row)
        if held is not None and held.version == skill.version:
            return replace(skill, text=held.text)
        if urlsplit(skill.read)[:2] != urlsplit(source)[:2]:
            raise ValueError("SKILL.md is on another host than the index")
        answer = await client.get(skill.read)
        answer.raise_for_status()
        return replace(skill, text=answer.text)
    except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError) as exc:
        log.warning("event=public_skill_unreadable name=%s error=%s", name, type(exc).__name__)
        return held


async def warm() -> None:
    """One read before a worker serves, bounded: a slow site delays a start by `WARM_S` at most."""
    if enabled():
        await _try_refresh(WARM_S)


async def keep_fresh() -> None:
    while True:
        await asyncio.sleep(REFRESH_S)
        await _try_refresh(REFRESH_S)


async def _try_refresh(limit_s: float) -> None:
    try:
        async with asyncio.timeout(limit_s), httpx.AsyncClient(timeout=TIMEOUT_S) as client:
            await refresh(client)
    except (httpx.HTTPError, TimeoutError, KeyError, TypeError, ValueError, AttributeError) as exc:
        log.warning("event=public_skills_unreadable error=%s", type(exc).__name__)


def file_urls(skill: Skill) -> list[str]:
    """Where each file SKILL.md points at is read, SKILL.md itself left out."""
    return [urljoin(skill.read, path) for path in skill.files if path != "SKILL.md"]
