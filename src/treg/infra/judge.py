"""The relevance judge — TypeSafe's System One API (Jev), asked one yes/no per candidate.

Infra: this module knows the wire format and nothing about search. It returns probabilities in
candidate order or a reason it could not, and it never raises — a judge that is down is a judge
that abstains, and the caller serves its keyword page. The single
request carries every candidate as one `state` and one Noul question per row; the API scores
them in parallel, so the page costs one round trip regardless of `len(candidates)`.

A candidate is an endpoint (`candidate_view`) or a whole job (`job_view`, the find page's unit of
recall); each gets its own question wording. Extra questions about the same state ride in the same
request: a Noul answers with a probability, a Choice with the option picked, its confidence and
every option's probability.

Answers are cached by the request itself (model, URL, state, questions): an agent that repeats a
query, or several agents asking the same thing, pays the judge once. The catalog's words are part of
the request, so a changed card, job or platform list is another key. Two layers: this process's
memory, bounded and TTL'd, then the shared store (`infra.kv`) for `search_judge_shared_ttl_s`, so
other processes and the next release reuse the answer. The shared entry is optional: a store that is
slow, down or wrong is a miss, and every search asks it afresh. Its key is a hash and its value holds
only numbers, the caller's question ids and platform slugs, never the query. Nothing waits for another
process's answer: several asking the same new thing at once each ask the judge, and the last one
written stays.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass

import httpx

from ..config import get_settings
from . import kv
from .tls import cached_ssl_context

log = logging.getLogger("treg.judge")

_CACHE_MAX = 5000
_CACHE_TTL_S = 3600.0
_cache: "OrderedDict[str, tuple[float, tuple[list[float], dict]]]" = OrderedDict()
_shared_writes: set[asyncio.Task] = set()

# A refusal that every later request will meet too (no credit, a bad or revoked key) is an
# outage, not a slow answer: search keeps serving the keyword page, so nothing else says so.
# Logged at ERROR, which reaches error tracking, at most once per status per window.
_OUTAGE_STATUSES = frozenset({401, 402, 403})
_OUTAGE_LOG_EVERY_S = 600.0
_outage_logged: dict[int, float] = {}


def _note_outage(status: int) -> None:
    now = time.monotonic()
    if status in _OUTAGE_STATUSES and now - _outage_logged.get(status, -_OUTAGE_LOG_EVERY_S) >= _OUTAGE_LOG_EVERY_S:
        _outage_logged[status] = now
        log.error("relevance judge refused with HTTP %s: search is serving the keyword page until "
                  "the judge account is fixed", status)


@dataclass(frozen=True)
class Judgement:
    probs: list[float] | None       # one per candidate, in order; None = the judge abstained
    ms: int
    tokens_in: int | None = None
    tokens_out: int | None = None
    error: str | None = None        # timeout | http_<status> | <ExceptionType>; None when answered
    cached: bool = False
    # answers to the caller's `extra` questions: a Noul's probability, or a Choice's
    # {"choice", "confidence", "probabilities"}; None = abstained
    extra: dict[str, float | dict] | None = None


def candidate_view(ep: dict, capability_text: str) -> dict:
    """What the judge reads about one endpoint — the row's own words, bounded, never the schema."""
    return {
        "id": ep["id"],
        "name": ep.get("name") or "",
        "summary": (ep.get("summary") or "")[:160],
        "capability": capability_text[:120],
        "platform": ep.get("platform") or "",
    }


def job_view(job: str, description: str, platform: str, providers: int, examples: list[str]) -> dict:
    """What the judge reads about one job: what it does, where, how many vendors sell it, and a few
    of the names they sell it under."""
    return {
        "id": job,
        "job": description,
        "platform": platform,
        "providers": providers,
        "examples": "; ".join(examples[:4])[:240],
    }


_QUESTIONS = {
    "endpoint": "Calling the API endpoint `{name}` would directly accomplish, or be a necessary "
                "step of, the task described in `task`, on the platform or data source the task implies.",
    "job": "Tools that do the job `{name}` would directly accomplish, or be a necessary step "
           "of, the task described in `task`.",
}


def request(query: str, candidates: list[dict], criteria: dict | None = None,
            extra: dict[str, dict] | None = None, job_criteria: dict | None = None) -> tuple[dict, dict]:
    """The `state` and `questions` of one judge request.

    A question names its candidate by kind and id, the key it has in the state. Pointed at by
    position (`candidates[24]`), Jev can answer about a neighbour of a long list. The kind is part
    of the name because an endpoint may share its job's id."""
    state: dict = {"task": query, "candidates": {}}
    questions: dict[str, dict] = {}
    for i, c in enumerate(candidates):
        kind = "job" if "job" in c else "endpoint"
        name = f"{kind} {c['id']}"
        state["candidates"][name] = {k: v for k, v in c.items() if k != "id"}
        questions[f"c{i}"] = {"type": "noul", "instructions": _QUESTIONS[kind].format(name=name)}
        fits = job_criteria if kind == "job" else criteria
        if fits:
            questions[f"c{i}"]["criteria"] = fits
    questions.update({f"x_{k}": q for k, q in (extra or {}).items()})
    return state, questions


def _cache_key(model: str, url: str, state: dict, questions: dict) -> str:
    same_task = {**state, "task": state["task"].strip().lower()}
    return hashlib.sha256(json.dumps([model, url, same_task, questions]).encode()).hexdigest()


def _extra_answer(answer: dict) -> float | dict:
    if answer.get("type") == "choice" or "choice" in answer:
        return {"choice": answer.get("choice"), "confidence": float(answer.get("confidence") or 0.0),
                "probabilities": {k: float(v) for k, v in (answer.get("probabilities") or {}).items()}}
    return float(answer["noul"])


def _cache_get(key: str) -> tuple[list[float], dict] | None:
    hit = _cache.get(key)
    if hit is None:
        return None
    stamp, probs = hit
    if time.monotonic() - stamp > _CACHE_TTL_S:
        _cache.pop(key, None)
        return None
    _cache.move_to_end(key)
    return probs


def _cache_put(key: str, answer: tuple[list[float], dict]) -> None:
    _cache[key] = (time.monotonic(), answer)
    _cache.move_to_end(key)
    while len(_cache) > _CACHE_MAX:
        _cache.popitem(last=False)


def _shared_key(key: str) -> str:
    return f"treg:search-judge:v1:{key}"


def _shared_ttl_s() -> int:
    """How long the shared store keeps an answer; 0 when there is no shared store or it is off."""
    return get_settings().search_judge_shared_ttl_s if kv.configured() else 0


def _whole(text: str, candidates: int, extra: dict[str, dict]) -> tuple[list[float], dict] | None:
    """The stored answer when it answers every question asked, else None."""
    def p(value) -> float:
        if not 0.0 <= float(value) <= 1.0:
            raise ValueError("not a probability")
        return float(value)
    try:
        probs, extras = json.loads(text)
        if len(probs) != candidates or extras.keys() != extra.keys():
            return None
        read: dict[str, float | dict] = {}
        for k, question in extra.items():
            if question.get("type") != "choice":
                read[k] = p(extras[k])
            elif extras[k]["choice"] in question["criteria"]:
                read[k] = {"choice": extras[k]["choice"], "confidence": p(extras[k]["confidence"]),
                           "probabilities": {o: p(v) for o, v in extras[k]["probabilities"].items()}}
            else:
                return None
        return [p(v) for v in probs], read
    except Exception:  # noqa: BLE001 - an entry that cannot be read is a missing one
        return None


async def _shared_get(key: str, candidates: int, extra: dict[str, dict]) -> tuple[list[float], dict] | None:
    try:
        text = await kv.store().get_text(_shared_key(key)) if _shared_ttl_s() > 0 else None
    except Exception:  # noqa: BLE001 - an unread answer is a missing one
        return None
    return _whole(text, candidates, extra) if text else None


def _shared_put(key: str, answer: tuple[list[float], dict], extra: dict[str, dict]) -> None:
    """Share a whole answer from a task of its own: the caller has its answer and waits for nothing."""
    ttl_s = _shared_ttl_s()
    text = json.dumps(answer, separators=(",", ":"))
    if ttl_s <= 0 or _whole(text, len(answer[0]), extra) is None:
        return

    async def write() -> None:
        try:
            await kv.store().set_text(_shared_key(key), text, ttl_s)
        except Exception:  # noqa: BLE001 - the next search that misses writes it
            pass
    task = asyncio.create_task(write(), name="treg-search-judge-share")
    _shared_writes.add(task)
    task.add_done_callback(_shared_writes.discard)


def clear_cache() -> None:
    _cache.clear()
    _outage_logged.clear()


async def judge(query: str, candidates: list[dict], *, api_key: str, model: str, url: str,
                timeout_s: float, criteria: dict | None = None, extra: dict[str, dict] | None = None,
                job_criteria: dict | None = None,
                transport: httpx.AsyncBaseTransport | None = None) -> Judgement:
    """Probabilities that each candidate accomplishes `query`. Never raises.

    `criteria` (Noul `true`/`false` descriptions) is attached to every endpoint question. A candidate
    in `job_view`'s shape (it carries `job`) is asked the job question instead, with `job_criteria`.
    `extra` maps ids to further questions about the same state (the query alone, say), Noul or
    Choice; they ride in the same request and come back as `Judgement.extra`, and are asked even
    with no candidates (a request of extras only). None of these changes what a caller passing none
    sends."""
    if not candidates and not extra:
        return Judgement(probs=[], ms=0, extra={})
    state, questions = request(query, candidates, criteria, extra, job_criteria)
    key = _cache_key(model, url, state, questions)
    cached = _cache_get(key)
    if cached is None:
        cached = await _shared_get(key, len(candidates), extra or {})
        if cached is not None:
            _cache_put(key, cached)
    if cached is not None:
        return Judgement(probs=cached[0], ms=0, cached=True, extra=cached[1])
    reply = await ask(state, questions, api_key=api_key, model=model, url=url,
                      timeout_s=timeout_s, transport=transport)
    if reply.answers is None:
        return Judgement(probs=None, ms=reply.ms, error=reply.error)
    try:
        probs = [float(reply.answers[f"c{i}"]["noul"]) for i in range(len(candidates))]
        extras = {k: _extra_answer(reply.answers[f"x_{k}"]) for k in (extra or {})}
    except Exception as exc:  # noqa: BLE001 — an abstaining judge, never a failed search
        log.warning("relevance judge failed: %s", exc)
        return Judgement(probs=None, ms=reply.ms, error=type(exc).__name__)
    _cache_put(key, (probs, extras))
    _shared_put(key, (probs, extras), extra or {})
    return Judgement(probs=probs, ms=reply.ms, tokens_in=reply.tokens_in, tokens_out=reply.tokens_out,
                     extra=extras)


@dataclass(frozen=True)
class Reply:
    answers: dict | None            # question id -> the API's answer object; None = no answer
    ms: int
    tokens_in: int | None = None
    tokens_out: int | None = None
    error: str | None = None        # timeout | http_<status> | <ExceptionType>; None when answered


async def ask(state: dict, questions: dict[str, dict], *, api_key: str, model: str, url: str,
              timeout_s: float, transport: httpx.AsyncBaseTransport | None = None) -> Reply:
    """One System One request: any `state`, any questions about it. Never raises; uncached.
    The caller reads and validates each answer it asked for."""
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport, verify=cached_ssl_context()) as client:
            r = await client.post(url, json={"state": state, "model": model, "questions": questions},
                                  headers={"Authorization": f"Bearer {api_key}"})
        ms = int((time.perf_counter() - t0) * 1000)
        if r.status_code != 200:
            _note_outage(r.status_code)
            return Reply(answers=None, ms=ms, error=f"http_{r.status_code}")
        data = r.json()
        usage = data.get("usage") or {}
        return Reply(answers=data.get("answers") or {}, ms=ms, tokens_in=usage.get("input_tokens"),
                     tokens_out=usage.get("output_tokens"))
    except httpx.TimeoutException:
        return Reply(answers=None, ms=int((time.perf_counter() - t0) * 1000), error="timeout")
    except Exception as exc:  # noqa: BLE001 — an abstaining judge
        log.warning("judge request failed: %s", exc)
        return Reply(answers=None, ms=int((time.perf_counter() - t0) * 1000), error=type(exc).__name__)
