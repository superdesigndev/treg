"""Server-rendered examples for the benchmark input selector. All inputs are fictional."""
from __future__ import annotations

import hashlib
from functools import cache
from html import escape
from pathlib import Path

from .benchmark_pages import Board

# Keep the example and the description tied to the board selected by the URL.
_PERSON = ("maya", "Maya Ortiz")
_DOMAIN = ("domain", "northwind.io")
_ROLE = ("job", "Head of Design")
_PROFILE = ("linkedin", "linkedin.com/in/maya-ortiz")
_SOURCES = {
    "name-company-domain": (_PERSON, _DOMAIN),
    "linkedin-url": (_PROFILE,),
    "job-title-company-domain": (_ROLE, _DOMAIN),
    "company-domain": (_DOMAIN,),
    "job-title-no-company": (_ROLE,),
    "search-description": (("search", "Design leaders at Northwind"),),
    "work-email": (("email", "maya.ortiz@northwind.io"),),
    "personal-email": (("email", "maya.ortiz@example.com"),),
    "structured-filters": (("cloud", "Cloud hosting"), ("pin", "Seattle")),
}

_QUESTIONS = {
    "work-email": {
        "name-company-domain": "Find a work email from a name and domain.",
        "linkedin-url": "Find a work email from a LinkedIn profile.",
    },
    "personal-email": {"linkedin-url": "Find a personal email from a LinkedIn profile."},
    "phone": {
        "linkedin-url": "Find a phone number from a LinkedIn profile.",
        "name-company-domain": "Find a phone number from a name and domain.",
    },
    "people-search": {
        "job-title-company-domain": "Find people by job title and company domain.",
        "company-domain": "Find people who work at a specific company.",
        "job-title-no-company": "Find people by job title across companies.",
        "search-description": "Describe the people you want to find.",
    },
    "people-enrich": {
        "linkedin-url": "Build a profile from a LinkedIn URL.",
        "work-email": "Build a profile from a work email.",
        "personal-email": "Build a profile from a personal email.",
        "name-company-domain": "Build a profile from a name and domain.",
    },
    "company-search": {"structured-filters": "Find companies by industry, location, and more."},
    "company-enrich": {"company-domain": "Get company details from a domain."},
}


def question(board: Board) -> str:
    return _QUESTIONS.get(board.slug, {}).get(board.input_slug, board.desc)


@cache
def _sprite_url() -> str:
    """A changed icon sheet needs a fresh URL even while the browser caches yesterday's SVG."""
    sprite = Path(__file__).parent / "web" / "media" / "benchmark" / "board-pixels.svg"
    version = hashlib.sha256(sprite.read_bytes()).hexdigest()[:10]
    return f"/media/benchmark/{sprite.name}?v={version}"


def _pixel(name: str) -> str:
    return (f'<svg class="px-{name}" aria-hidden="true">'
            f'<use href="{_sprite_url()}#{name}"/></svg>')


def _wiring(board: Board) -> str:
    sources = _SOURCES[board.input_slug]
    chips = "".join(f'<span>{_pixel(icon)}{escape(label)}</span>' for icon, label in sources)
    if len(sources) == 1:
        paths = ["M210 40V120" if board.slug == "personal-email" else "M210 40V86"]
    else:
        paths = ["M132 40v9q0 12 12 12h36q12 0 12 12v13", "M288 40v9q0 12-12 12h-36q-12 0-12 12v13"]
    wires = "".join(f'<path d="{d}"/><path class="pulse" pathLength="1" d="{d}"/>' for d in paths)
    return (f'<div class="demo-source">{chips}</div>'
            f'<svg class="demo-wires" viewBox="0 0 420 122" aria-hidden="true">{wires}</svg>')


def _printer(result: str, key: str) -> str:
    return f"""<div class="machine printer">
    <div class="vents" aria-hidden="true"></div>
    <div class="lcd" aria-hidden="true">
      <svg viewBox="0 0 60 20" shape-rendering="crispEdges">
        <path class="streaks" fill="currentColor" d="M6 8h8v1H6zm4 3h6v1h-6zm36-3h8v1h-8zm-2 3h6v1h-6z"/>
        <g class="envelope">
          <path fill="#163f2c" d="M20 7h2V6h2V5h2V4h2V3h4v1h2v1h2v1h2v1h2v11H20z"/>
          <g class="letter">
            <path fill="#163f2c" d="M23 1h14v12H23z"/><path fill="#f6fff1" d="M24 2h12v10H24z"/>
            <path fill="#118453" d="M27 6h2v1h1V6h1V5h1V4h2v2h-1v1h-1v1h-1v1h-3V8h-1z"/>
          </g>
          <path fill="#163f2c" d="M20 7h3v1h2v1h2v1h2v1h2v-1h2V9h2V8h2V7h3v11H20z"/>
          <path fill="#7cd99e" d="M21 8h1v1h2v1h2v1h2v1h4v-1h2v-1h2V9h2V8h1v9H21z"/>
          <path fill="#c2f5ca" d="M21 16h2v-1h2v-1h2v-1h2v-1h2v1h2v1h2v1h2v1h2v1H21z"/>
        </g>
        <path class="glint" fill="currentColor" d="M42 2h1v2h2v1h-2v2h-1V5h-2V4h2zM17 13h1v1h1v1h-1v1h-1v-1h-1v-1h1z"/>
      </svg>
    </div>
    {key}
    <div class="paper-slot"><div class="mail-slip">{result}{_pixel("check")}</div></div>
  </div>"""


def _post(result: str, key: str) -> str:
    return f"""<div class="post-envelope">
      <div class="post-liner"></div>
      <div class="post-note">{_pixel("email")}{result}{_pixel("check")}</div>
      <div class="post-pocket"></div>
      <div class="post-seal">{_pixel("heart")}</div>
      {key}
    </div>"""


def _pager(result: str, key: str) -> str:
    digits = "".join(f'<span>{c}</span>' if not c.isspace() else c for c in result)
    return f"""<div class="machine pager">
      <div class="pager-speaker"></div>
      <div class="lcd">
        <div class="pager-status" aria-hidden="true"><i></i><i></i><i></i><i></i><b></b></div>
        {_pixel("handset")}<div class="digits" role="img" aria-label="{result}"><span aria-hidden="true">{digits}</span></div>
      </div>
      <div class="pager-lights"><i></i><i></i><i></i></div>
      {key}
    </div>"""


def _finder(result: str, key: str) -> str:
    # Repeat the end of the strip offscreen so a whole row stays visible as it advances.
    faces = ("curly", "specs", "maya", "bob", "beard")
    portraits = "".join(f'<i>{_pixel(face)}</i>' for face in faces + faces[-2:])
    return f"""<div class="machine finder-deck">
      <div class="film"><div class="portraits">{portraits}</div><div class="focus-ring"></div></div>
      <div class="match">{_pixel("search")}{result}{_pixel("check")}</div>
      {key}
    </div>"""


def _credential(result: str, key: str) -> str:
    return f"""<div class="credential">
      <div class="clip"></div>
      <div class="id-portrait">{_pixel("maya")}<i></i></div>
      <div class="id-data">
        <strong>Maya Ortiz {_pixel("check")}</strong>
        <span>{result}</span><span>Northwind</span>
      </div>
      <div class="id-code"></div>
      {key}
    </div>"""


def _city(result: str, key: str) -> str:
    return f"""<div class="machine city">
      <div class="city-screen">
        <div class="skyline"></div>
        <div class="loupe">
          <svg class="px-cloud" viewBox="0 0 20 14" aria-hidden="true">
            <use href="{_sprite_url()}#cloud"/>
            <path fill="currentColor" d="M5 5h2v1h1v1h1v2H8v1H7v1H5V9h1V8h1V7H5z"/>
            <path class="terminal-cursor" fill="currentColor" d="M10 9h5v2h-5z"/>
          </svg>
        </div>
      </div>
      <div class="match">{_pixel("domain")}{result}{_pixel("check")}</div>
      {key}
    </div>"""


def _map(result: str, key: str) -> str:
    return f"""<div class="atlas">
      <div class="streets">
        <svg class="itinerary" viewBox="0 0 340 148" preserveAspectRatio="none" aria-hidden="true">
          <path d="M21 119H65V88H107V56H142" pathLength="1"/>
          <circle cx="21" cy="119" r="4"/>
        </svg>
        {_pixel("pin")}
        <div class="map-label">{result}{_pixel("check")}</div>
      </div>
      {key}
    </div>"""


_DEVICES = {
    "work-email": _printer,
    "personal-email": _post,
    "phone": _pager,
    "people-search": _finder,
    "people-enrich": _credential,
    "company-search": _city,
    "company-enrich": _map,
}


def example(board: Board, result: str, replay_icon: str) -> str:
    name = escape(board.name)
    key = (f'<button class="demo-replay" type="button" hidden aria-label="Replay {name.lower()} example" '
           f'title="Replay example">{replay_icon}</button>')
    device = _DEVICES[board.slug](escape(result), key)
    return f"""<div class="board-demo" data-test="{escape(board.slug)}" role="group" aria-label="{name} example">
      {_wiring(board)}
      {device}
    </div>"""
