"""What a page's text says, with no catalog knowledge: a wall or an error document standing in for the
page, a chat answer's text block, and the Instagram accounts a page names. Pure, so routed expressions
and provider plugins share them."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

_MISSING = object()


def fold(text: str) -> str:
    """Lowercase, accents stripped, punctuation to spaces: `Café-Société` and `cafe societe` meet."""
    import unicodedata
    t = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())


_URL = re.compile(r"(?:https?:)?//\S+|www\.\S+", re.I)
_WALL_READ_MAX = 20_000    # characters of text: a wall is never this long, so a longer page is not read further
WALL_SCAN_MAX = 256_000   # characters plus one per node, links and markup included, before the page is left unjudged
WALL_NODES_MAX = 50_000   # values visited, strings or not, before the page is left unjudged
_WALL_URL_MAX = 4096       # a longer string is not a bare link
_WALL_CHARS_MAX = 1000     # a wall page is short: past this, a phrase is the page talking about it
_WALL_GENERIC_WORDS = 25   # two common phrases decide only on a page this short, or a real page saying them stays a page
_WALL_GENERIC_ONE = 15     # one common phrase decides only on a page shorter still
# Said only by an interstitial (a captcha or a browser check standing in for the page).
_WALL_PHRASES = tuple(fold(p) for p in (
    "verify you are human", "verify that you are human", "verifying you are human",
    "confirm you are human", "confirm you are a human", "prove you are human",
    "recaptcha requires verification", "complete the captcha", "solve the captcha",
    "checking your browser", "pardon our interruption", "complete the security check",
    "needs to review the security of your connection", "click the button below to continue shopping"))
# Also said by real pages (a profile with a sign-in line, a form with "I'm not a robot").
_WALL_GENERIC = tuple(fold(p) for p in (
    "are you a robot", "not a robot", "human verification", "security checkpoint", "verify your browser",
    "attention required", "access to this page has been denied", "you have been blocked", "request was blocked",
    "access denied", "access restricted", "enable javascript", "enable js", "javascript is disabled",
    "javascript is required", "turn on javascript", "enable cookies", "cookies are disabled",
    "cookies must be enabled", "accept cookies to continue", "sign in to continue", "log in to continue",
    "login to continue", "sign in to view", "log in to view", "sign up to view", "join to view",
    "create an account to", "create a free account to", "you must be logged in", "please log in",
    "please sign in"))
_WALL_SECONDARY = (fold("forgot password"),)   # counted only beside a common phrase, never alone


def wall_page_one(page: Any, budget: list[int]) -> bool:
    parts, size = [], 0
    stack = [iter((page,))]
    while stack:
        v = next(stack[-1], _MISSING)
        if v is _MISSING:
            stack.pop()
            continue
        budget[0] += 1
        budget[1] += len(v) + 1 if isinstance(v, str) else 1
        if budget[0] > WALL_NODES_MAX or budget[1] > WALL_SCAN_MAX:
            return False
        if isinstance(v, (dict, list)):
            if budget[0] + len(v) > WALL_NODES_MAX:   # every item would be visited: stop before it
                return False
            stack.append(iter(v.values() if isinstance(v, dict) else v))
        elif isinstance(v, str):
            if v[:64].lstrip().startswith("<") or (len(v) <= _WALL_URL_MAX and _URL.fullmatch(v.strip())):
                continue
            size += len(v)
            if size > _WALL_READ_MAX:
                return False
            parts.append(v)
    if not parts:
        return False
    raw = _URL.sub(" ", " ".join(parts)).strip()
    if not raw or raw[:1] in ("{", "["):
        return False
    text = f" {fold(raw)} "
    if len(raw) <= _WALL_CHARS_MAX and any(f" {p} " in text for p in _WALL_PHRASES):
        return True
    said = sum(f" {p} " in text for p in _WALL_GENERIC)
    if not said:
        return False
    said += sum(f" {p} " in text for p in _WALL_SECONDARY)
    words = len(re.findall(r"\w+", raw))
    return words < (_WALL_GENERIC_WORDS if said > 1 else _WALL_GENERIC_ONE)


def wall_page(page: Any) -> bool:
    """True when an extracted page (a page object, its text, or a non-empty list whose items are
    all walls) is not content: its text, links and markup left out, says it is a wall. An
    interstitial's phrase (a captcha, a browser check) decides on a page of at most 1,000
    characters; phrases real pages also carry (sign in to view, not a robot, access denied, enable
    JavaScript or cookies) only on a short page: two of them under twenty-five words, one alone
    under fifteen. A short answer is not a wall for
    being short ("OK", an address, a price). A structured answer (text starting with `{` or `[`), a
    page past 20,000 characters of text, 256,000 characters in all or 50,000 values (never read
    further) and a blank page are never walls: emptiness is the row's own miss rule."""
    if isinstance(page, list):
        if not page or len(page) > WALL_NODES_MAX:
            return False
        budget = [0, 0]
        return all(wall_page_one(item, budget) for item in page)
    return wall_page_one(page, [0, 0])


# An error document standing in for the page (a CDN's refusal, a browser's own error page) gives
# these words a line of their own; a page that discusses the error writes them inside a sentence.
_ERROR_LINE = re.compile(r"(?:error )?(?:the request could not be satisfied|http error [45]\d\d)")
_ERROR_PAGE_NODES_MAX = 200


def error_page(page: Any) -> bool:
    """True when an extracted page (its text, or a page object) is the target's own error document
    relayed as content: at most 1,000 characters of text, bare links left out, with a line that is
    only an error document's words ("The request could not be satisfied", "HTTP ERROR 403"). For a
    provider that answers 200 and reports no target status; a larger or deeper answer is a page."""
    lines, size, seen, stack = [], 0, 0, [page]
    while stack:
        v = stack.pop()
        seen += 1
        if seen > _ERROR_PAGE_NODES_MAX:
            return False
        if isinstance(v, dict):
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
        elif isinstance(v, str) and not _URL.fullmatch(v.strip()):
            size += len(v)
            if size > _WALL_CHARS_MAX:
                return False
            lines.extend(v.splitlines())
    return any(_ERROR_LINE.fullmatch(fold(line)) for line in lines)


_LOCALE_SEGMENT = re.compile(r"[a-z]{2}(?:[-_][a-z]{2})?")


def lost_path(requested: Any, final: Any) -> bool:
    """True when the page asked for had a path but the provider ended on the site's home page: the
    root, or one locale segment (`/`, `/en`, `/en-us/`). A provider that reports where it finally
    read the page names both fields in its miss rule, so a redirect to a storefront or a sign-in
    root is not taken for the page. Missing either address is never a loss."""
    if not isinstance(requested, str) or not isinstance(final, str) or not requested or not final:
        return False
    asked = [s for s in urlsplit(requested).path.split("/") if s]
    ended = [s for s in urlsplit(final).path.split("/") if s]
    if not asked or len(ended) > 1:
        return False
    if ended and not _LOCALE_SEGMENT.fullmatch(ended[0].lower()):
        return False
    return len(asked) > len(ended)


def _field_empty(v: Any, budget: list[int]) -> bool:
    if v in (None, "", [], {}):
        return True
    if isinstance(v, str):
        if not v[0].isspace():
            return False
        budget[1] += len(v) + 1
        return budget[1] <= WALL_SCAN_MAX and v.isspace()
    if isinstance(v, list):
        for x in v:
            budget[0] += 1
            if budget[0] > WALL_NODES_MAX:
                return False
            if x is None or x == "":
                continue
            if not isinstance(x, str) or not x[0].isspace():
                return False
            budget[1] += len(x) + 1
            if budget[1] > WALL_SCAN_MAX or not x.isspace():
                return False
        return True
    return False


def pages_miss(pages: Any, *fields: str) -> bool:
    """True when `pages` has no usable page: not a non-empty list, or every item is empty across
    `fields`, a wall page, or (when an arg is written `requested->final`) a `lost_path` redirect.
    Shares one wall_page scan budget across the batch and leaves oversized batches unjudged."""
    if not isinstance(pages, list) or not pages:
        return True
    if len(pages) > WALL_NODES_MAX:
        return False
    redirect = None
    text_fields = []
    for f in fields:
        if isinstance(f, str) and "->" in f:
            req, fin = f.split("->", 1)
            redirect = (req, fin)
        elif isinstance(f, str):
            text_fields.append(f)
    budget = [0, 0]
    for item in pages:
        if not isinstance(item, dict):
            budget[0] += 1
            continue
        if redirect and lost_path(item.get(redirect[0]), item.get(redirect[1])):
            budget[0] += 1
            continue
        if text_fields and all(_field_empty(item.get(k), budget) for k in text_fields):
            budget[0] += 1
            continue
        if not wall_page_one(item, budget):
            return False
        if budget[0] > WALL_NODES_MAX or budget[1] > WALL_SCAN_MAX:
            return False
    return budget[0] <= WALL_NODES_MAX and budget[1] <= WALL_SCAN_MAX


# An Instagram handle in page text: `instagram.com/<handle>` anywhere, or `@<handle>` on a page that
# mentions Instagram (elsewhere an @ is as likely an X or TikTok handle). Not after a word or a dot, so
# an email address is no handle.
_IG_HANDLE = re.compile(r"(?:instagram\.com/|(?<![\w.@])@)([A-Za-z0-9_](?:[A-Za-z0-9_.]{0,28}[A-Za-z0-9_])?)")
_IG_LINK_ONLY = re.compile(r"instagram\.com/")
# Instagram's own paths, which look like handles after `instagram.com/`.
_IG_RESERVED = {"p", "reel", "reels", "explore", "stories", "accounts", "tv", "about", "developer", "legal",
                "direct", "instagram", "web", "help", "privacy", "terms"}


def instagram_mentions(results: list) -> Iterator[tuple[dict, str, str]]:
    """Each Instagram account the search results' passages name, first mention only, in page order:
    the result, the handle and the words around the mention."""
    seen: set[str] = set()
    for r in results:
        if not isinstance(r, dict):
            continue
        text = " ".join(t for t in (r.get("highlights") or []) if isinstance(t, str))
        on_instagram = "instagram" in (text + " " + str(r.get("url") or "")).lower()
        for m in _IG_HANDLE.finditer(text):
            if not on_instagram and not _IG_LINK_ONLY.match(text, m.start()):
                continue
            handle = m.group(1)
            # An all-digit handle is a real account (`instagram.com/433`) only in a link; after an @
            # it is as likely a number in prose.
            if (handle.lower() in _IG_RESERVED or handle.lower() in seen
                    or (handle.isdigit() and not _IG_LINK_ONLY.match(text, m.start()))):
                continue
            seen.add(handle.lower())
            yield r, handle, " ".join(text[max(0, m.start() - 40):m.end() + 100].split())


def assistant_text_block(output: Any) -> dict | None:
    """The first nonblank `output_text` block in the last assistant message with text."""
    if not isinstance(output, list):
        return None
    for message in reversed(output):
        if not isinstance(message, dict) or message.get("type") != "message":
            continue
        content = message.get("content")
        if message.get("role") not in (None, "assistant") or not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "output_text":
                continue
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                return block
    return None


def http_error(v: Any) -> bool:
    """True when `v` is an HTTP error status, 400 to 599 (an int or a numeric string). A provider that
    answers 200 while reporting the TARGET's own status in the body names that field in its miss rule,
    so the target's error page is not an extracted page."""
    try:
        return 400 <= int(v) <= 599
    except (TypeError, ValueError):
        return False
