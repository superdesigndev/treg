"""Context.dev scrape formats, outcomes and credit bounds."""

from __future__ import annotations

from html.parser import HTMLParser

from ..catalog.routing.paths import wall_page
from . import Answer, Request

_FORMATS = ("markdown", "html", "images", "screenshot", "bytes", "parse", "product", "highlights",
            "json", "network", "changes")
_EXTRAS = {"product": 1, "highlights": 1, "json": 4, "network": 1}
_SHARED_OPTIONS = frozenset({
    "country", "viewport", "theme", "dismissCookies", "dismissPopups", "waitFor", "settleAnimations",
    "mainContentOnly", "includeSelectors", "excludeSelectors", "includeFrames", "parsers",
})


def scrape_request(request: Request) -> dict | None:
    body = request.body if isinstance(request.body, dict) else {}
    formats = body.get("formats")
    if (not isinstance(formats, dict) or not any(formats.values())
            or any(k not in _FORMATS or type(v) is not bool for k, v in formats.items())):
        return {"parameter": "body.formats", "message": "Enable at least one supported scrape format with true."}
    if formats.get("changes") or "changesParams" in body:
        return {"parameter": "body.formats.changes", "message": "Use your own key for change history."}
    shared = body.get("sharedParams", {})
    if not isinstance(shared, dict) or shared.keys() - _SHARED_OPTIONS:
        return {"parameter": "body.sharedParams",
                "message": "Use your own key for browser actions, profiles, headers, proxies or other custom options."}
    parsers = shared.get("parsers", {})
    if not isinstance(parsers, dict) or parsers.keys() - {"pdf"}:
        return {"parameter": "body.sharedParams.parsers", "message": "Only the PDF parser is supported."}
    pdf = parsers.get("pdf", {})
    if (not isinstance(pdf, dict) or pdf.keys() - {"startPage", "endPage", "ocr", "includeNumberedPages"}
            or pdf.get("ocr", "off") != "off"):
        return {"parameter": "body.sharedParams.parsers.pdf", "message": "Use your own key for PDF OCR."}
    return None


def scrape_credits(request: Request) -> int:
    """One base credit per page. Each paid format can succeed independently."""
    body = request.body if isinstance(request.body, dict) else {}
    formats = body.get("formats")
    if not isinstance(formats, dict):
        return 1 + sum(_EXTRAS.values())
    return 1 + sum(price for name, price in _EXTRAS.items() if formats.get(name))


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = False
        self.media = False

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.hidden = True
        if tag in ("img", "video", "audio", "svg", "canvas", "iframe"):
            self.media = True

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _html_hit(value: str) -> bool:
    if len(value) > 64_000:
        return True
    reader = _VisibleText()
    try:
        reader.feed(value)
        reader.close()
    except (ValueError, AssertionError):
        return True
    text = " ".join(reader.parts).strip()
    return bool(text or reader.media) and not wall_page(text)


def scrape_miss(request: Request | None, answer: Answer) -> bool:
    """Context reports success per requested format, including partial HTTP 200 answers."""
    body = answer.body if isinstance(answer.body, dict) else {}
    for name in _FORMATS:
        part = body.get("parsed" if name == "parse" else name)
        if not isinstance(part, dict) or part.get("requested") is False or part.get("success") is False:
            continue
        value = part.get("data")
        if isinstance(value, str):
            value = value.strip()
        if not value:
            continue
        if name == "markdown" and isinstance(value, str) and wall_page(value):
            continue
        if name == "html" and isinstance(value, str) and not _html_hit(value):
            continue
        if name == "bytes" and (not isinstance(value, dict) or not value.get("base64")):
            continue
        return False
    return True
