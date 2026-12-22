"""The adapters' tiny expression language: dotted paths, `coalesce`, `/ N`, predicates, and a few
named transforms. Small on purpose — anything that needs code is a named transform here, not YAML."""

from __future__ import annotations

import functools
import json

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, unquote_plus

_MISSING = object()
_INDEX = re.compile(r"^(\w+)\[(\d+)\]$")


def get_path(doc: Any, path: str) -> Any:
    """`a.b[0].c` → value or None. Missing anywhere → None (never raises). `.` is the root (a body
    that IS the list: seranking's keyword rows)."""
    if path in (".", ""):
        return doc
    cur = doc
    for seg in path.split("."):
        if cur is None:
            return None
        if re.fullmatch(r"\[(\d+)\]", seg):  # a root-level list: `[0].followers`
            i = int(seg[1:-1])
            cur = cur[i] if isinstance(cur, list) and i < len(cur) else None
            continue
        m = _INDEX.match(seg)
        if m:
            cur = cur.get(m.group(1)) if isinstance(cur, dict) else None
            i = int(m.group(2))
            cur = cur[i] if isinstance(cur, list) and i < len(cur) else None
        elif isinstance(cur, dict):
            cur = cur.get(seg, None)
        else:
            return None
    return cur


def values(value: Any) -> list | None:
    """Read rows from an object keyed by ID/domain, or preserve an existing row list."""
    if isinstance(value, dict):
        return list(value.values())
    return value if isinstance(value, list) else None


def set_path(doc: dict, path: str, value: Any) -> None:
    """`body.enrichmentType.getWorkEmails` → nested set (creating dicts)."""
    cur = doc
    parts = path.split(".")
    for seg in parts[:-1]:
        nxt = cur.get(seg)
        if not isinstance(nxt, dict):
            nxt = cur[seg] = {}
        cur = nxt
    cur[parts[-1]] = value


def split_first(name: Any) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return None
    return name.strip().split()[0]


def split_last(name: Any) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return None
    parts = name.strip().split()
    return parts[-1] if len(parts) > 1 else None


def after(v: Any, sep: Any) -> str | None:
    """`after('Business Services/Advertising', '/')` → 'Advertising'; None without the separator."""
    if not isinstance(v, str) or not isinstance(sep, str) or not sep or sep not in v:
        return None
    return v.split(sep, 1)[1].strip() or None


def one_place(v: Any) -> str | None:
    """`one_place('Dublin')` → 'Dublin'; None for a place in several parts ('London, United Kingdom',
    'Oregon, United States'), which a provider's single city field cannot hold without changing it."""
    if not isinstance(v, str) or "," in v:
        return None
    return v.strip() or None


def join(*parts: Any) -> str | None:
    words = [str(p).strip() for p in parts if isinstance(p, str) and p.strip()]
    return " ".join(words) if words else None


def phrase(*parts: Any) -> str | None:
    """`phrase(q, title)` → the parts as one text, each part left out when the text so far already
    says it as whole words (case-insensitive): a title the caller also wrote into `q`, or a `q`
    built from it. "CTO" is not said by "semiconductor"."""
    words: list[str] = []
    for p in parts:
        if not (isinstance(p, str) and p.strip()):
            continue
        if not _says(" ".join(words), p.strip()):
            words.append(p.strip())
    return " ".join(words) if words else None


def or_text(v: Any) -> str | None:
    """`or_text(['CTO', 'CIO'])` → "CTO or CIO": a list of alternatives as one text a semantic search
    reads, so a text join that skips lists still says them. A string stays as written; None when
    nothing in it is text."""
    vals = [v] if isinstance(v, str) else v if isinstance(v, list) else []
    words = [x.strip() for x in vals if isinstance(x, str) and x.strip()]
    return " or ".join(words) if words else None


# The domains a creator platform's profiles live on (`platform` in people.search).
PLATFORM_SITES = {"instagram": ("instagram.com",), "tiktok": ("tiktok.com",), "youtube": ("youtube.com",),
                  "x": ("x.com", "twitter.com"), "twitch": ("twitch.tv",)}


# How a page names a platform, for a search that reads the open web for its creators. A bare name,
# so `phrase` leaves it out when q already says it ("Instagram fitness coaches").
PLATFORM_WORDS = {"instagram": "Instagram", "tiktok": "TikTok", "youtube": "YouTube", "x": "Twitter", "twitch": "Twitch"}


def platform_words(platform: Any) -> str | None:
    """`platform_words('x')` → 'Twitter': the platform as a search text says it."""
    return PLATFORM_WORDS.get(platform.strip().lower()) if isinstance(platform, str) else None


def platform_sites(platform: Any) -> list[str] | None:
    """`platform_sites('x')` → ['x.com', 'twitter.com']: where a platform's creator profiles are."""
    sites = PLATFORM_SITES.get(platform.strip().lower()) if isinstance(platform, str) else None
    return list(sites) if sites else None


# Each platform's account paths, tried on the URL's path without query or trailing slash: a match
# is (platform, handle, account path). Anything else (a post, a song, a live page) names no account.
# Instagram and X put the handle first, so their reserved first words are pages, not accounts.
# Lengths are the platforms' maxima only: an account named under older rules (Twitch `xqc`) is still one.
_IG_PAGES = {"p", "reel", "reels", "tv", "explore", "stories", "accounts", "direct", "about", "legal",
             "developer", "web", "challenge", "emails", "session", "privacy"}
_X_PAGES = {"i", "search", "hashtag", "home", "intent", "share", "explore", "settings", "messages",
            "notifications", "compose", "tos", "privacy", "login", "signup", "jobs"}
_TWITCH_PAGES = {"directory", "videos", "search", "settings", "downloads", "jobs", "turbo", "p", "subscriptions",
                 "wallet", "drops", "inventory", "store", "prime", "moderator"}
_ACCOUNT_PATHS = {
    "instagram.com": ("instagram", r"([A-Za-z0-9._]{1,30})(?:/.*)?", _IG_PAGES),
    "tiktok.com": ("tiktok", r"(@[A-Za-z0-9._]{1,24})(?:/.*)?", set()),
    # A YouTube handle may be written in any script (`@料理研究家`): word characters, `.`, `-`, `·`
    "youtube.com": ("youtube", r"(@[\w.\-·]{1,30}|(?:channel|c|user)/[A-Za-z0-9_-]+)(?:/.*)?", set()),
    "x.com": ("x", r"([A-Za-z0-9_]{1,15})(?:/.*)?", _X_PAGES),
    "twitter.com": ("x", r"([A-Za-z0-9_]{1,15})(?:/.*)?", _X_PAGES),
    "twitch.tv": ("twitch", r"([A-Za-z0-9_]{1,25})(?:/.*)?", _TWITCH_PAGES),
}


def _page(url: Any) -> tuple[str, str] | None:
    """(host, path) of a platform URL: lower-case host without www./m., path percent-decoded
    (`/@%E6%96%99` is `/@料`) without query, fragment or slashes at either end. None for any other host."""
    if not isinstance(url, str):
        return None
    m = re.match(r"(?i)^(?:https?://)?(?:www\.|m\.|mobile\.)?([^/?#]+)/*([^?#]*)", url.strip())
    if not m or m.group(1).lower() not in _ACCOUNT_PATHS:
        return None
    return m.group(1).lower(), unquote(m.group(2)).strip("/")


def account_key(url: Any) -> tuple[str, str, str] | None:
    """(platform, handle, account URL) of the account a creator platform page belongs to:
    `instagram.com/ana.slot/reel/x` → ('instagram', 'ana.slot', 'https://www.instagram.com/ana.slot'),
    `twitter.com/Coach/status/1` → ('x', 'coach', 'https://x.com/Coach'). A handle is lower-case,
    as the platforms match it; a YouTube channel id keeps its case. None for a page that names no account (`instagram.com/p/<id>`,
    `tiktok.com/music/…`, `youtube.com/watch`) or a host not in `PLATFORM_SITES`."""
    page = _page(url)
    if page is None:
        return None
    host, path = page
    platform, pattern, reserved = _ACCOUNT_PATHS[host]
    m = re.fullmatch(pattern, path)
    if not m or m.group(1).split("/")[0].lower() in reserved:
        return None
    handle = m.group(1)
    base = {"instagram": "https://www.instagram.com", "tiktok": "https://www.tiktok.com",
            "youtube": "https://www.youtube.com", "x": "https://x.com", "twitch": "https://www.twitch.tv"}[platform]
    # A channel id is case-sensitive; a handle is not
    return platform, handle if "/" in handle else handle.lower(), f"{base}/{handle}"


def account_url(url: Any) -> str | None:
    """The account URL `account_key` reads from a platform page, or None."""
    key = account_key(url)
    return key[2] if key else None


def person_page(entities: Any, url: Any) -> bool:
    """Whether an open-web result is about one person: the provider tagged a person on it, or it is a
    LinkedIn profile or a platform account. A creator list, an article or a paper is a page that may
    name many people, not a person."""
    return has_type(entities, "person") or bool(account_url(url)) or bool(
        isinstance(url, str) and re.search(r"linkedin\.com/in/[^/?#]+", url, re.I))


def platform_profiles(results: Any) -> list | None:
    """A platform search's results as one row per account: a post or video page stands for the
    account that posted it (its `url` the account's, its `title` the handle), the account's own page
    preferred when both come back, and an account seen again (`x.com/coach` and
    `twitter.com/Coach/status/1`) is left out. Results on any other host (professional profiles) pass
    unchanged; a platform page that names no account is left out, as it is no person. The provider's
    own results stay in `raw`."""
    if not isinstance(results, list):
        return None
    out: list = []
    at: dict[tuple[str, str], tuple[int, bool]] = {}  # (platform, handle) -> (row index, own page)
    for r in results:
        url = r.get("url") if isinstance(r, dict) else None
        page = _page(url)
        if page is None:
            out.append(r)
            continue
        key = account_key(url)
        if key is None:
            continue
        platform, handle, account = key
        path = account.split("/", 3)[3]  # `ana.slot`, `@ana`, `channel/UC1`
        own_page = page[1].lower() == path.lower()
        # A channel id is no name: the page's own title is the better one there
        title = path if path.startswith("@") else f"@{path}" if "/" not in path else r.get("title")
        row = {**r, "url": account} if own_page else {**r, "url": account, "title": title}
        if (platform, handle) not in at:
            at[(platform, handle)] = (len(out), own_page)
            out.append(row)
        elif own_page and not at[(platform, handle)][1]:  # the account's own page says more about the person
            out[at[(platform, handle)][0]] = row
            at[(platform, handle)] = (at[(platform, handle)][0], True)
    return out


def people_category(platform: Any) -> str | None:
    """Exa's `people` category (professional profiles), except for creators on a platform."""
    return None if platform_sites(platform) else "people"


def _says(text: str, part: str) -> bool:
    """Whether `text` holds `part` as whole words, case-insensitive. A domain ('example.com') is
    whole only as the entire host: 'example.com.au' and 'sub.example.com' do not say it."""
    if re.fullmatch(r"[\w-]+(?:\.[\w-]+)+", part):
        pattern = rf"(?<![\w.-]){re.escape(part)}(?![\w-]|\.[\w-])"
    else:
        pattern = rf"(?<!\w){re.escape(part)}(?!\w)"
    return re.search(pattern, text, re.IGNORECASE) is not None


def people_text(full_name: Any, title: Any, company_domain: Any, location: Any, country: Any) -> str | None:
    """`people_text('Jane Doe', 'CTO', 'stripe.com', 'Dublin', 'Ireland')` → "Jane Doe, CTO at
    stripe.com in Dublin, Ireland": who (the name, the title, both, or "people" when only the
    company is known), at the company, in the place, as a profile search reads a brief. The country
    follows the location unless the location already says it. A title listing several roles stays
    as written; a list of titles reads "CTO or CIO". None when it names no person, role or company; a part not a string is left out."""
    said = lambda v: v.strip() if isinstance(v, str) and v.strip() else None  # noqa: E731
    role = or_text(title)
    name, domain = said(full_name), said(company_domain)
    if not (name or role or domain):
        return None
    text = ", ".join(w for w in (name, role) if w) or "people"
    if domain:
        text += f" at {domain}"
    where = said(location)
    if (land := said(country)) and not (where and _says(where, land)):
        where = f"{where}, {land}" if where else land
    return f"{text} in {where}" if where else text


def place(*parts: Any) -> str | None:
    """`place(city, state, country)` → "Berlin, Germany": the non-empty parts, in order, each once."""
    seen: list[str] = []
    for p in parts:
        if isinstance(p, str) and p.strip() and p.strip() not in seen:
            seen.append(p.strip())
    return ", ".join(seen) or None


def texts(v: Any) -> str | None:
    """`texts(highlights)` — a list of passages as one text; a string passes through."""
    if isinstance(v, list):
        v = " ".join(str(x).strip() for x in v if isinstance(x, str) and x.strip())
    return v if isinstance(v, str) and v.strip() else None


def has_type(items: Any, kind: Any) -> bool:
    return isinstance(items, list) and any(isinstance(i, dict) and i.get("type") == kind for i in items)


def of_type(items: Any, kind: Any) -> dict | None:
    """`of_type(socials, 'linkedin')` — the first object in a list whose `type` is `kind`."""
    if not isinstance(items, list):
        return None
    return next((i for i in items if isinstance(i, dict) and i.get("type") == kind), None)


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


def year(v: Any) -> int | None:
    """`year('2016-01-01T00:00:00Z')` → 2016: the year of a number, of text that is only a four-digit
    year, or of an ISO date or date-time. A year outside 1000-9999 (a provider's `0`, `0000-00-00`) and
    any other text (`2000 or 2001`) give None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        y = v
    elif isinstance(v, str) and re.fullmatch(r"\d{4}", v.strip()):
        y = int(v.strip())
    elif isinstance(v, str) and re.match(r"\d{4}-\d{2}-\d{2}", v.strip()):
        try:
            y = datetime.fromisoformat(v.strip()).year
        except ValueError:
            return None
    else:
        return None
    return y if 1000 <= y <= 9999 else None


def iso_time(v: Any) -> str | None:
    """`iso_time(1789483497)` → '2026-09-15T14:44:57Z': epoch seconds as the ISO date-time other
    providers answer. Zero, a negative number and anything that is not a number give None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        return None
    try:
        return datetime.fromtimestamp(int(v), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


# LinkedIn's company size buckets, by their lower bound.
_LINKEDIN_SIZES = {1: "1-10", 2: "2-10", 11: "11-50", 51: "51-200", 201: "201-500", 501: "501-1000",
                   1001: "1001-5000", 5001: "5001-10000", 10001: "10001+"}


def linkedin_size(v: Any) -> str | None:
    """`linkedin_size(51)` → '51-200': a LinkedIn company size bucket from its lower bound, as some
    providers send it. Any other number passes through as text; 0 and anything else give None."""
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        return None
    return _LINKEDIN_SIZES.get(v, str(v))


_USD = re.compile(r"\$?\s*(\d+(?:\.\d+)?)\s*([KMB]?)", re.I)
_USD_SCALE = {"": 1, "K": 10**3, "M": 10**6, "B": 10**9}


def usd(v: Any) -> int | None:
    """`usd('$2.7M')` → 2700000: whole US dollars from a number, digits (`'26400000'`) or a short
    amount (`'130K'`, `'$9.4B'`). Zero, a negative and any other text give None: providers write 0
    for an amount they do not know."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        n = v
    elif isinstance(v, str) and (m := _USD.fullmatch(v.strip().replace(",", ""))):
        n = float(m.group(1)) * _USD_SCALE[m.group(2).upper()]
    else:
        return None
    return round(n) if n > 0 else None


def finest(codes: Any) -> str | None:
    """`finest(['52', '521', '521110'])` → '521110': the first code of a list, refined to the
    longest later code in its own branch (one that starts with it); a code of another branch is
    never taken for a finer one (`['54151', '513210']` → '54151')."""
    found = [str(c) for c in codes if isinstance(c, (str, int)) and not isinstance(c, bool) and str(c)] \
        if isinstance(codes, list) else []
    if not found:
        return None
    return max((c for c in found if c.startswith(found[0])), key=len)


def length(items: Any) -> int | None:
    return len(items) if isinstance(items, (list, dict, str)) else None


def dfs_location(country: Any) -> int | None:
    """DataForSEO's location_code for a country: its country codes are Google Ads geo target ids,
    2000 + the ISO 3166-1 numeric code (us 2840, gb 2826, ma 2504). Takes an alpha-2 code, `uk`, or
    a country name. None for a value that names no country, so the adapter sends no location and
    the plan reports `country` as ignored instead of asking about the United States."""
    code = _country_code(country if country not in (None, "") else "us")
    numeric = _table("country_numeric.json").get(code or "")
    return 2000 + int(numeric) if numeric else None


def dfs_country(location_code: Any, location_name: Any) -> str | None:
    """Read a country-level DataForSEO location as ISO alpha-2; cities and coordinates have no such code."""
    if location_code is None:
        return upper(iso_country(location_name))
    code = str(location_code)
    if len(code) != 4 or not code.startswith("2"):
        return None
    return next((alpha.upper() for alpha, numeric in _table("country_numeric.json").items()
                 if numeric == code[1:]), None)


def dfs_keyword(text: Any) -> str | None:
    """DataForSEO decodes '+' and percent escapes in a JSON keyword."""
    return text.replace("%", "%25").replace("+", "%2B") if isinstance(text, str) else None


def dfs_keyword_text(keyword: Any) -> str | None:
    return unquote_plus(keyword) if isinstance(keyword, str) else None


def seranking_source(country: Any) -> str:
    c = str(country or "us").lower()
    return "uk" if c == "gb" else c


def lower(v: Any) -> Any:
    """Lower case; a list is lowered item by item."""
    if isinstance(v, list):
        return [lower(x) for x in v]
    return v.lower() if isinstance(v, str) else v


def upper(v: Any) -> Any:
    """Upper case; a list is raised item by item."""
    if isinstance(v, list):
        return [upper(x) for x in v]
    return v.upper() if isinstance(v, str) else v


def zero_based(position: Any) -> int | None:
    """The zero-based offset of a result numbered from one."""
    if isinstance(position, str) and position.isascii() and position.isdigit():
        try:
            position = int(position.lstrip("0") or "0")
        except ValueError:
            return None
    return position - 1 if type(position) is int and position >= 1 else None


def at_least(v: Any, floor: Any) -> Any:
    """A provider minimum (`pagination.size must not be less than 10`, lusha) applied to the
    caller's limit — the caller still pays the provider's price for the rows it insists on."""
    try:
        return max(int(v), int(floor))
    except (TypeError, ValueError):
        return floor


def ceil_to(v: Any, step: Any) -> Any:
    """Round a caller's limit UP to a provider's step (results come in pages of 10): 25 -> 30."""
    try:
        s = int(step)
        return max(s, -(-int(v) // s) * s)
    except (TypeError, ValueError):
        return step


def at_most(v: Any, ceiling: Any) -> int:
    """Cap a provider's page size while keeping the routed quote at that same maximum."""
    try:
        return max(1, min(int(v), int(ceiling)))
    except (TypeError, ValueError):
        return int(ceiling)


def linkedin_handle(v: Any) -> str | None:
    """`https://www.linkedin.com/in/patrickcollison/` → `patrickcollison` (hunter wants the handle)."""
    if not isinstance(v, str) or not v:
        return None
    m = re.search(r"linkedin\.com/(?:in|company)/([^/?#]+)", v, re.I)
    return m.group(1) if m else (v if "/" not in v else None)


def linkedin_url(v: Any, page: str = "in") -> str | None:
    """A handle → the public profile URL (`page` = `company` for a company page); a URL passes
    through; a scheme-less URL (`linkedin.com/in/x`, `www.linkedin.com/in/x`) gets `https://`.
    Anything else that is not handle-shaped (no letter or digit, or a `/`, `?`, `#` or space in
    it: `N/A`, `-`) is None, never `/in/N/A`."""
    if not isinstance(v, str) or not v:
        return None
    v = v.strip()
    if v.startswith("http"):
        return v
    m = re.match(r"^((?:[a-z]{2,3}\.)?(?:www\.)?linkedin\.com)(/.*)$", v, re.I)  # anchored: the HOST is linkedin, not a path that mentions it
    if m:
        return f"https://{m.group(1).lower()}{m.group(2)}"   # lower-cased host so linkedin_handle() can derive from it
    handle = v.strip("/")
    if not re.search(r"[^\W_]", handle) or re.search(r"[/?#\s]", handle):
        return None
    return f"https://www.linkedin.com/{'company' if page == 'company' else 'in'}/{handle}"


def free_mail(domain: Any) -> bool:
    """True for a mailbox domain anyone can open (gmail.com, outlook.com, ...)."""
    return isinstance(domain, str) and _is_free_mail(domain.lower())


def _is_free_mail(domain: str) -> bool:
    return domain in _FREE_MAIL or _REGIONAL_MAIL.fullmatch(domain) is not None


def personal_email(v: Any) -> bool:
    """True for an address at a free mailbox (`free_mail`)."""
    return isinstance(v, str) and "@" in v and free_mail(v.rsplit("@", 1)[1].strip())


def email_domain(v: Any) -> str | None:
    if not isinstance(v, str) or "@" not in v:
        return None
    d = v.rsplit("@", 1)[1].lower()
    return None if _is_free_mail(d) else d


# yahoo.ca, hotmail.com.ar. Not outlook or live: some of those country domains are other companies'.
_REGIONAL_MAIL = re.compile(r"(?:yahoo|hotmail)\.(?:com?\.)?[a-z]{2}")
# Mailboxes anyone can open (global and regional free mail, ISP mail, common disposable and alias services):
# their domain says nothing about the person's company.
_FREE_MAIL = frozenset({
    # global free mail
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
    "ymail.com", "rocketmail.com", "aol.com", "aim.com", "icloud.com", "me.com", "mac.com",
    "proton.me", "protonmail.com", "protonmail.ch", "pm.me", "tutanota.com", "tuta.io", "zoho.com",
    "zohomail.com", "gmx.com", "gmx.net", "mail.com", "email.com", "hey.com", "fastmail.com",
    "yandex.com", "yandex.ru", "ya.ru", "mail.ru", "inbox.ru", "list.ru", "bk.ru", "rambler.ru",
    # regional free mail
    "qq.com", "foxmail.com", "163.com", "126.com", "yeah.net", "sina.com", "sina.cn", "sohu.com",
    "aliyun.com", "139.com", "naver.com", "daum.net", "hanmail.net", "nate.com", "yahoo.co.jp",
    "yahoo.co.uk", "yahoo.fr", "yahoo.de", "yahoo.es", "yahoo.it", "yahoo.com.br", "yahoo.co.in",
    "hotmail.co.uk", "hotmail.fr", "hotmail.de", "hotmail.it", "hotmail.es", "outlook.de", "outlook.fr",
    "outlook.es", "outlook.jp", "outlook.at", "outlook.be", "outlook.cl", "outlook.co.id", "outlook.co.il",
    "outlook.co.th", "outlook.com.ar", "outlook.com.au", "outlook.com.br", "outlook.com.gr", "outlook.com.tr",
    "outlook.com.vn", "outlook.cz", "outlook.dk", "outlook.hu", "outlook.ie", "outlook.in", "outlook.it",
    "outlook.kr", "outlook.my", "outlook.ph", "outlook.pt", "outlook.sa", "outlook.sg", "outlook.sk",
    "live.at", "live.be", "live.ca", "live.cl", "live.cn", "live.co.za", "live.com.ar", "live.com.au",
    "live.com.mx", "live.com.pt", "live.de", "live.dk", "live.ie", "live.in", "live.it", "live.jp", "live.nl",
    "live.no", "live.se", "live.co.uk", "live.fr", "web.de", "gmx.de", "gmx.at", "gmx.ch",
    "t-online.de", "freenet.de", "orange.fr", "wanadoo.fr", "free.fr", "laposte.net", "sfr.fr",
    "libero.it", "virgilio.it", "tiscali.it", "seznam.cz", "wp.pl", "onet.pl", "o2.pl", "interia.pl",
    "uol.com.br", "bol.com.br", "terra.com.br", "rediffmail.com",
    # ISP mail
    "comcast.net", "verizon.net", "att.net", "sbcglobal.net", "bellsouth.net", "cox.net", "charter.net",
    "earthlink.net", "optonline.net", "btinternet.com", "sky.com", "virginmedia.com", "talktalk.net",
    "shaw.ca", "rogers.com", "sympatico.ca", "bigpond.com", "optusnet.com.au", "xtra.co.nz",
    # disposable
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "temp-mail.org", "tempmail.com",
    "yopmail.com", "trashmail.com", "sharklasers.com", "getnada.com", "dispostable.com",
    "maildrop.cc", "throwawaymail.com", "mohmal.com", "emailondeck.com", "fakeinbox.com",
    # forwarding aliases: a real company's site, but anyone can get an address there
    "duck.com", "privaterelay.appleid.com", "mozmail.com", "relay.firefox.com", "simplelogin.com",
    "simplelogin.co", "simplelogin.fr", "slmail.me", "aleeas.com", "8alias.com", "addy.io", "anonaddy.com",
    "anonaddy.me", "passmail.net", "passmail.com", "passinbox.com", "33mail.com",
})


def host(v: Any) -> str | None:
    """`https://www.stripe.com:8443/about#team` → `stripe.com`: the host name alone, without a
    port, user, path, query or fragment; an IPv6 literal keeps its brackets (`[2001:db8::1]`); a
    bare domain passes through."""
    if not isinstance(v, str) or not v:
        return None
    s = re.split(r"[/?#]", re.sub(r"^[a-z][a-z0-9+.-]*://", "", v.strip().lower()), maxsplit=1)[0]
    s = s.rsplit("@", 1)[-1]
    s = s[:s.index("]") + 1] if s.startswith("[") and "]" in s else s.split(":", 1)[0]
    return s[4:] if s.startswith("www.") else s or None


def fmt(template: Any, *args: Any) -> str | None:
    """`fmt('https://www.instagram.com/{}', username)` — a URL from a key. None if any arg is missing."""
    if not isinstance(template, str) or any(a is None for a in args):
        return None
    return template.format(*args)


def obj(*kv: Any) -> dict | None:
    """`obj('domain', company_domain, 'limit', 5)` → {"domain": …, "limit": 5}; missing values are dropped."""
    out = {kv[i]: kv[i + 1] for i in range(0, len(kv) - 1, 2) if kv[i + 1] is not None}
    return out or None


def tca_filter(attribute: Any, value: Any) -> str | None:
    """`tca_filter('about.industries', industry)` — The Companies API's JSON-string `query` filter."""
    if value is None:
        return None
    return json.dumps([{"attribute": attribute, "operator": "or", "sign": "equals", "values": [value]}])


def csv(v: Any) -> str | None:
    """`csv(keywords)` — a list as one comma-separated value (serpapi's `q` for several keywords)."""
    if v is None:
        return None
    return ",".join(str(x) for x in v) if isinstance(v, list) else str(v)


_TABLES: dict[str, dict[str, str]] = {}


def _table(name: str) -> dict[str, str]:
    """An ISO 3166 table keyed by lowercase alpha-2 code, generated from pycountry: `countries.json`
    (common names), `country_numeric.json` (the numeric code), `country_alpha3.json`."""
    if name not in _TABLES:
        from pathlib import Path
        _TABLES[name] = json.loads((Path(__file__).resolve().parents[3] / "catalog" / name).read_text())
    return _TABLES[name]


def _country_code(v: Any) -> str | None:
    """`TH`, `th`, `Thailand` or `uk` -> `th`/`gb`; None when the value names no ISO country."""
    if not isinstance(v, str) or not v.strip():
        return None
    key = v.strip().lower()
    if key == "uk":
        return "gb"
    names = _table("countries.json")
    if key in names:
        return key
    return next((code for code, name in names.items() if name.lower() == key), None)


def address_country(address: Any, country: Any) -> str | None:
    """`address_country('San Francisco, 94041, US', 'United States')` → 'San Francisco, 94041, United
    States': an address with its country named once. A last part that is the country's code becomes
    its name; an address that already names the country stays as it is; otherwise the country is
    appended. Either part alone passes through."""
    addr = address.strip() if isinstance(address, str) and address.strip() else None
    land = country.strip() if isinstance(country, str) and country.strip() else None
    if addr is None or land is None:
        return addr or land
    parts = [p.strip() for p in addr.split(",")]
    code = _country_code(land)
    if code and parts[-1].lower() == code:
        return ", ".join(parts[:-1] + [land])
    if _says(addr, land):
        return addr
    return f"{addr}, {land}"


def iso_country(v: Any) -> str | None:
    """`TH`, `th`, `Thailand` or `uk` -> `th`/`gb`; None when the value names no ISO country."""
    return _country_code(v)


_COUNTRY_ALIASES = {
    "uk": "gb", "u k": "gb", "great britain": "gb", "britain": "gb", "england": "gb", "scotland": "gb",
    "wales": "gb", "usa": "us", "u s": "us", "u s a": "us", "united states of america": "us",
    "turkey": "tr", "czechia": "cz", "russian federation": "ru", "viet nam": "vn", "holland": "nl",
    "macau": "mo", "macau sar": "mo", "macao sar": "mo", "macao s a r": "mo", "ivory coast": "ci",
    "cote divoire": "ci",
    "uae": "ae", "u a e": "ae", "republic of korea": "kr", "korea republic of": "kr", "korea": "kr",
    "korea democratic people s republic of": "kp", "hong kong sar": "hk", "hong kong s a r": "hk",
    "hong kong sar china": "hk", "people s republic of china": "cn", "taiwan province of china": "tw",
    "iran islamic republic of": "ir", "syrian arab republic": "sy",
    "lao people s democratic republic": "la", "moldova republic of": "md",
    "tanzania united republic of": "tz", "bolivia plurinational state of": "bo",
    "venezuela bolivarian republic of": "ve", "palestine": "ps",
    "democratic republic of the congo": "cd", "congo the democratic republic of the": "cd",
    "brunei": "bn", "swaziland": "sz", "macedonia": "mk", "cape verde": "cv", "sint maarten": "sx",
    "myanmar burma": "mm", "burma": "mm", "british virgin islands": "vg", "us virgin islands": "vi",
    "falkland islands": "fk", "east timor": "tl", "republic of ireland": "ie", "bosnia": "ba",
    "trinidad tobago": "tt", "micronesia federated states of": "fm", "vatican": "va", "holy see": "va",
}
_COUNTRY_NAMES: dict[str, str] = {}


def country_alpha2(v: Any) -> str | None:
    """`country_alpha2('Türkiye')` → 'TR': a provider's country field as an ISO 3166-1 alpha-2 code,
    from a code, a name or another common spelling (`The Netherlands`, `U.K.`, `Turkey`), accents
    and punctuation aside; None for anything else. Only for a field that holds a country: it reads
    more spellings than `iso_country`, which free text goes through."""
    if not isinstance(v, str) or not v.strip():
        return None
    key = _fold(v).removeprefix("the ")
    names = _table("countries.json")
    if not _COUNTRY_NAMES:
        _COUNTRY_NAMES.update({_fold(name): code for code, name in names.items()})
    code = _COUNTRY_ALIASES.get(key) or (key if key in names else _COUNTRY_NAMES.get(key)) or next(
        (alpha2 for alpha2, alpha3 in _table("country_alpha3.json").items() if alpha3.lower() == key), None)
    return code.upper() if code else None


def country_names() -> frozenset[str]:
    """Every ISO 3166 country's common name, lower-cased."""
    return frozenset(n.lower() for n in _table("countries.json").values())


def country_code(v: Any) -> Any:
    """`country_code('United Kingdom')` → 'gb': the ISO 3166 alpha-2 code, lowercase, for providers that
    take only a code. A value that names no ISO country passes through, so the provider still says why.
    A list is read item by item."""
    if isinstance(v, list):
        return [country_code(x) for x in v]
    code = country_alpha2(v)
    return code.lower() if code else v


def country_alpha3(v: Any) -> Any:
    """`country_alpha3('uk')` → 'GBR': the ISO 3166 alpha-3 code, for providers that take only that. A
    value that names no ISO country passes through, so the provider still says why. A list is read
    item by item."""
    if isinstance(v, list):
        return [country_alpha3(x) for x in v]
    code = country_alpha2(v)
    return _table("country_alpha3.json")[code.lower()] if code else v


def country_name(v: Any) -> str | None:
    """`country_name('fr')` → 'France' — the ISO 3166 alpha-2 table (catalog/countries.json, generated
    from pycountry, common names). Providers that filter on a location NAME (icypeas, lusha, apollo)
    get this; code-taking providers keep the code. A name passes through. A list is read item by
    item."""
    if isinstance(v, list):
        return [n for n in (country_name(x) for x in v) if n] or None
    if not isinstance(v, str) or not v.strip():
        return None
    return _table("countries.json").get(v.strip().lower(), v if len(v) > 3 else None)


def as_list(v: Any) -> Any:
    """A scalar the provider wants as a one-element array (`domains: ["stripe.com"]`)."""
    if v is None:
        return None
    return v if isinstance(v, list) else [v]


def first(v: Any) -> Any:
    """The first item of a list (the one country a place belongs to); a scalar passes through."""
    if isinstance(v, list):
        return next((x for x in v if x not in (None, "")), None)
    return v


def union(*parts: Any) -> list | None:
    """`union(list(industry), industry_v1(industry))` → every value once, in order: a provider whose
    vocabulary mixes two spellings of a list gets both. A text differing only in case counts once.
    None when nothing is left."""
    out: list = []
    seen: set = set()
    for p in parts:
        for x in p if isinstance(p, list) else [p]:
            key = x.lower() if isinstance(x, str) else json.dumps(x, sort_keys=True)
            if x not in (None, "") and key not in seen:
                seen.add(key)
                out.append(x)
    return out or None


def items(*vals: Any) -> list | None:
    """`items(a, b, c)` → [a, b, c] without the missing ones: a provider's list of conditions built
    from whichever the caller sent. None when none is."""
    out = [v for v in vals if v not in (None, "", [], {})]
    return out or None


def objs(key: Any, values: Any, *extra: Any) -> list | None:
    """`objs('country', ['US', 'CA'])` → [{country: US}, {country: CA}]: one object per value, each
    with the `extra` key/value pairs too (`objs('v', names, 'b', 'country')`). None for no values."""
    vals = [v for v in (values if isinstance(values, list) else [values]) if v not in (None, "")]
    if not isinstance(key, str) or not vals:
        return None
    more = {extra[i]: extra[i + 1] for i in range(0, len(extra) - 1, 2) if extra[i + 1] is not None}
    return [{key: v, **more} for v in vals]


def all_of(conditions: Any) -> Any:
    """`all_of(items(a, b))` → one condition as itself, several under `{op: and, conditions}`: a
    provider whose filters are a condition tree (Crustdata). None for none."""
    if not isinstance(conditions, list) or not conditions:
        return None
    return conditions[0] if len(conditions) == 1 else {"op": "and", "conditions": conditions}


def conds(field_name: Any, kind: Any, values: Any) -> list | None:
    """`conds('basic_info.description', '[.]', keywords)` → one `{field, type, value}` condition per
    value, for a provider whose filters are a condition tree (Crustdata). None for no values."""
    return objs("value", values, "field", field_name, "type", kind)


def add(v: Any, n: Any) -> Any:
    """`add(employees_min, -1)` → the number plus `n`: a provider whose lower bound is exclusive."""
    if isinstance(v, bool) or not isinstance(v, int) or isinstance(n, bool) or not isinstance(n, int):
        return None
    return v + n


def _industry_v1_table() -> dict[str, str]:
    """LinkedIn v2 industry label -> its legacy (v1) label, from LinkedIn's public code tables: the
    same id where v2 kept one, else the nearest v2 ancestor that has a v1 id."""
    if "linkedin_industries_v1.json" not in _TABLES:
        _table("linkedin_industries_v1.json")
        _TABLES["_v1_labels"] = {v.lower(): v for v in _TABLES["linkedin_industries_v1.json"].values()}
        _TABLES["_v2_labels"] = {k.lower(): k for k in _TABLES["linkedin_industries_v1.json"]}
    return _TABLES["linkedin_industries_v1.json"]


def industry_v1(v: Any) -> list | None:
    """`industry_v1('Software Development')` → ['Computer Software']: LinkedIn v2 industry labels in
    LinkedIn's legacy (v1) vocabulary, for providers that index only the old labels. A label that is
    already v1 is kept; one with no v1 equivalent is left out, so the provider is told nothing rather
    than a word it would not match. None when no label is left."""
    table = _industry_v1_table()
    v1, v2 = _TABLES["_v1_labels"], _TABLES["_v2_labels"]
    out: list[str] = []
    for x in v if isinstance(v, list) else [v]:
        if not isinstance(x, str) or not x.strip():
            continue
        key = x.strip().lower()
        label = table.get(v2.get(key, "")) or v1.get(key)
        if label and label not in out:
            out.append(label)
    return out or None


def industry_v1_all(v: Any) -> list | None:
    """`industry_v1` for a list that must arrive whole (an exclusion): None unless every label has a
    legacy equivalent, so a provider is never sent part of what the caller excluded."""
    labels = [x for x in (v if isinstance(v, list) else [v]) if isinstance(x, str) and x.strip()]
    mapped = [industry_v1(x) for x in labels]
    if not labels or any(m is None for m in mapped):
        return None
    return industry_v1(labels)


def _industry_key(label: str) -> str:
    """One key for the spellings of an industry label: case, `&`, and the commas (LeadOcean:
    semicolons) of a list are not part of the name."""
    key = re.sub(r"[,;]?\s*(?:&|\band\b)\s*", " and ", label.lower().replace(";", ","))
    return re.sub(r"\s+", " ", key).strip()


def _labels(v: Any) -> list[str]:
    return [x for x in (v if isinstance(v, list) else [v]) if isinstance(x, str) and x.strip()]


@functools.lru_cache(maxsize=4)
def _closed_industries(name: str) -> dict[str, str]:
    """`_industry_key` -> the value on one provider's list. A legacy LinkedIn label the list lacks
    points at the name it has now (`linkedin_industries_renamed.json`). The nearest-ancestor table
    behind `industry_v1` is no use backwards: it files Fire Protection under Judiciary."""
    listed = {_industry_key(x): x for x in _table(name)}
    renamed = {_industry_key(legacy): next((listed[k] for x in now if (k := _industry_key(x)) in listed), None)
               for legacy, now in _table("linkedin_industries_renamed.json").items()}
    return {**{k: v for k, v in renamed.items() if v}, **listed}


def _industry_on(name: str, v: Any) -> list | None:
    """Industry labels as the values of one provider's closed list, in any case and with `&` or `and`.
    A word on no list is left out; None when nothing is left."""
    listed = _closed_industries(name)
    return list(dict.fromkeys(listed[k] for x in _labels(v) if (k := _industry_key(x)) in listed)) or None


def _whole(name: str, v: Any) -> list | None:
    """`_industry_on` for a list that must arrive whole (an exclusion): None unless every label is on
    the provider's list, so it is never sent part of what the caller excluded."""
    labels = _labels(v)
    return _industry_on(name, labels) if labels and all(_industry_on(name, x) for x in labels) else None


def hunter_industry(v: Any) -> list | None:
    """`hunter_industry('airlines/aviation')` → ['Airlines and Aviation'] (https://hunter.io/files/industries.json)."""
    return _industry_on("hunter_industries.json", v)


def hunter_industry_all(v: Any) -> list | None:
    return _whole("hunter_industries.json", v)


def leadocean_industry(v: Any) -> list | None:
    """`leadocean_industry('Technology, Information and Internet')` → ['Technology; Information and
    Internet'] (the `industry` enum of https://api.leadocean.io/openapi.json)."""
    return _industry_on("leadocean_industries.json", v)


def leadocean_industry_all(v: Any) -> list | None:
    return _whole("leadocean_industries.json", v)


# Words that make a phrase a job title by itself: its head noun, or a rank it opens with.
_ROLE_NOUNS = frozenset("""
    accountant administrator advisor adviser agent agronomist analyst architect assistant associate attorney
    banker broker buyer ceo cfo chairman chairperson chief chro cio ciso cmo cofounder consultant controller coo
    coordinator counsel cpo cro cto cdo designer developer director editor engineer executive foreman founder head
    intern lawyer lead leader manager nurse officer operator owner partner physician planner president principal
    producer professor programmer recruiter representative researcher scientist secretary specialist strategist
    superintendent supervisor teacher technician trader treasurer writer""".split())
_ROLE_RANKS = frozenset({"vp", "svp", "evp", "avp", "head", "chief", "director", "vice president"})


def _is_title(part: str) -> bool:
    text = part.lower().replace("co-founder", "cofounder")
    head = re.split(r"\s+(?:of|for|in|at)\s+", text)[0].split()
    return bool(head) and (head[-1] in _ROLE_NOUNS or head[-1].removesuffix("s") in _ROLE_NOUNS
                           or head[0] in _ROLE_RANKS or " ".join(head[:2]) in _ROLE_RANKS)


# A part that says where a role is, not what it is.
_TITLE_PLACES = frozenset("""
    africa amer americas anz apac apj asia benelux dach emea eu europe global international latam mea mena na
    nordics remote uk us usa worldwide""".split()) | {"asia pacific", "latin america", "middle east", "north america"}


# A rank that borrows what follows the next one: 'Assistant or Associate Professor', 'Head or Director of Sales'.
_TITLE_BORROWS = _ROLE_RANKS | {"assistant", "associate", "deputy", "executive", "lead", "manager", "principal"}
_TITLE_LINK = re.compile(r"(,(?:\s*(?:and|or)\s)?|\sor\s)", re.I)


def _title_parts(piece: str) -> list[str]:
    """The titles in one text without `;` or `|`: one item when it is one title."""
    text = " ".join(piece.split())
    # One title that lists skills or bosses: 'Executive Assistant to the CEO, CFO and COO'.
    if re.search(r"[()\[\]]|\b(?:to|for)\b", text, flags=re.I):
        return [text]
    split = _TITLE_LINK.split(text)
    parts, links = [p.strip() for p in split[::2]], [x.strip(", ").lower() for x in split[1::2]]
    if not all(parts):
        kept = [i for i, p in enumerate(parts) if p]
        parts, links = [parts[i] for i in kept], [links[i - 1] for i in kept[1:]]
    if len(parts) > 1 and (last := re.fullmatch(r"(\S+) and (\S+)", parts[-1], flags=re.I)) and all(map(_is_title, last.groups())):
        parts[-1:] = last.groups()
        links.append("and")
    if len(parts) < 2 or any(_is_place(p) for p in parts):
        return [text]
    if all(map(_is_title, parts)):
        borrowed = any(link and a.lower() in _TITLE_BORROWS and " " in b for a, b, link in zip(parts, parts[1:], links, strict=False))
        # 'Senior Vice President, General Counsel' is how one person's title is written.
        one = len(parts) == 2 and not links[0] and any(" " in p for p in parts)
        return [text] if borrowed or one else parts
    # Five or more parts on bare commas are a list a program joined, once two of them are titles:
    # in 'Director of Sales,Marketing,Operations,Finance,HR' one role covers every part.
    joined = len(parts) > 4 and not any(links) and ", " not in text and sum(map(_is_title, parts)) > 1
    return parts if joined else [text]


def _is_place(part: str) -> bool:
    return part.lower() in _TITLE_PLACES or part.lower() in country_names()


def titles(v: Any) -> Any:
    """`titles('CEO, Founder')` → ['CEO', 'Founder']: several job titles written in one string, as a
    list. Split only where each part stands by itself: 'Marketing Manager, EMEA' and 'Director of
    Sales or Marketing' are one title, and half of one matches strangers. One title is returned as sent."""
    out: dict[str, str] = {}
    for text in _labels(v):
        pieces = [p.strip() for p in re.split(r"[;|]", text) if p.strip()]
        parts = [t for p in pieces for t in _title_parts(p)]
        if len(pieces) > 1 and not all(map(_is_title, parts)):
            parts = [text]
        for t in parts:
            out.setdefault(t.lower(), t)
    return list(out.values()) if len(out) > 1 else v


def places(city: Any, state: Any, countries: Any) -> list | None:
    """`places('London', None, ['CA', 'GB'])` → ['London, CA', 'London, GB']: a city or state with
    each country asked, in turn; with no country, the city and state alone. None when no part is sent."""
    lands = [c for c in (countries if isinstance(countries, list) else [countries]) if isinstance(c, str) and c.strip()]
    out = [p for p in (place(city, state, c) for c in (lands or [None])) if p]
    return list(dict.fromkeys(out)) or None


def long_words(v: Any) -> list | None:
    """Keywords for a provider that takes only 3 to 100 characters each (Prospeo): the list when every
    keyword fits, else None, so the provider is never sent part of the question."""
    words = [x.strip() for x in (v if isinstance(v, list) else [v]) if isinstance(x, str) and x.strip()]
    if not words or any(not 3 <= len(w) <= 100 for w in words):
        return None
    return words


def ampersand(v: Any) -> Any:
    """`ampersand('Wine and Spirits')` → 'Wine & Spirits': the spelling some providers index labels in.
    A list is read item by item."""
    if isinstance(v, list):
        return [ampersand(x) for x in v]
    return re.sub(r"\s+and\s+", " & ", v) if isinstance(v, str) else v


def semicolons(v: Any) -> Any:
    """`semicolons('Technology, Information and Internet')` → 'Technology; Information and Internet':
    a label whose comma a provider would read as a list separator. A list is read item by item."""
    if isinstance(v, list):
        return [semicolons(x) for x in v]
    return v.replace(",", ";") if isinstance(v, str) else v


def slug(v: Any) -> Any:
    """`slug('IT Services and IT Consulting')` → 'it-services-and-it-consulting': a lowercase,
    hyphenated tag. A list is read item by item."""
    if isinstance(v, list):
        return [x for x in (slug(y) for y in v) if x] or None
    if not isinstance(v, str):
        return v
    return re.sub(r"[^a-z0-9]+", "-", v.lower()).strip("-") or None


# Company size bands by provider vocabulary: (label, low, high), high None = open-ended.
_SIZE_BANDS: dict[str, list[tuple[Any, int, int | None]]] = {
    "linkedin": [("1-10", 1, 10), ("11-50", 11, 50), ("51-200", 51, 200), ("201-500", 201, 500),
                 ("501-1000", 501, 1000), ("1001-5000", 1001, 5000), ("5001-10000", 5001, 10000),
                 ("10001+", 10001, None)],
    "companyenrich": [("1-10", 1, 10), ("11-50", 11, 50), ("51-200", 51, 200), ("201-500", 201, 500),
                      ("501-1K", 501, 1000), ("1K-5K", 1001, 5000), ("5K-10K", 5001, 10000),
                      ("over-10K", 10001, None)],
    "tomba": [("1-10", 1, 10), ("11-50", 11, 50), ("51-250", 51, 250), ("251-1K", 251, 1000),
              ("1K-5K", 1001, 5000), ("5K-10K", 5001, 10000), ("10K-50K", 10001, 50000), ("50K-100K", 50001, 100000),
              ("100K+", 100001, None)],
    "quickenrich": [("< 5", 1, 4), ("5 - 19", 5, 19), ("20 - 99", 20, 99), ("100 - 249", 100, 249),
                    ("250 - 499", 250, 499), ("500 - 999", 500, 999), ("1000 - 4999", 1000, 4999),
                    ("5000 - 9999", 5000, 9999), (">10000", 10000, None)],
    # Its labels share their edges ("200-500", "500-1k"); each band is read from one past the lower edge,
    # so a range ending at 500 does not take "500-1k".
    "thecompaniesapi": [("1-10", 1, 10), ("10-50", 11, 50), ("50-200", 51, 200), ("200-500", 201, 500),
                        ("500-1k", 501, 1000), ("1k-5k", 1001, 5000), ("5k-10k", 5001, 10000), ("over-10k", 10001, None)],
}
_SIZE_BANDS["lusha"] = [({"min": lo, "max": hi} if hi else {"min": lo}, lo, hi) for _, lo, hi in _SIZE_BANDS["linkedin"]]


def size_bands(low: Any, high: Any, scheme: Any) -> list | None:
    """`size_bands(51, 500, 'linkedin')` → ['51-200', '201-500']: a provider's own company-size bands
    that overlap the employee range asked. One end may be missing. None when neither is sent or the
    scheme is unknown."""
    num = lambda x: x if isinstance(x, int) and not isinstance(x, bool) else None  # noqa: E731
    lo, hi = num(low), num(high)
    bands = _SIZE_BANDS.get(scheme) if isinstance(scheme, str) else None
    if bands is None or (lo is None and hi is None):
        return None
    out = [label for label, a, b in bands if (hi is None or a <= hi) and (lo is None or b is None or b >= lo)]
    return out or None


def company_text(industry: Any, keywords: Any, country: Any, state: Any, city: Any, low: Any, high: Any) -> str | None:
    """`company_text('Software Development', ['payments'], 'Ireland', None, 'Dublin', 11, 50)` →
    "Software Development companies in Dublin, Ireland with 11 to 50 employees, about payments": a
    structured company search as the sentence a semantic search reads. None when it names nothing."""
    said = lambda v: [x.strip() for x in (v if isinstance(v, list) else [v]) if isinstance(x, str) and x.strip()]  # noqa: E731
    kinds, words, lands = said(industry), said(keywords), said(country)
    where = place(*said(city), *said(state), " or ".join(lands) or None)
    num = lambda x: x if isinstance(x, int) and not isinstance(x, bool) else None  # noqa: E731
    lo, hi = num(low), num(high)
    size = (f"{lo} to {hi} employees" if lo is not None and hi is not None
            else f"at least {lo} employees" if lo is not None else f"at most {hi} employees" if hi is not None else None)
    if not (kinds or words or where or size):
        return None
    text = (" or ".join(kinds) + " companies") if kinds else "companies"
    text += f" in {where}" if where else ""
    text += f" with {size}" if size else ""
    return text + (f", about {', '.join(words)}" if words else "")


def tca_filters(*pairs: Any) -> str | None:
    """`tca_filters('about.industries', industries, 'about.totalEmployees', bands)` — The Companies
    API's JSON-string `query`: one `equals` condition per attribute that has values. None for none."""
    conditions = []
    for i in range(0, len(pairs) - 1, 2):
        vals = [v for v in (pairs[i + 1] if isinstance(pairs[i + 1], list) else [pairs[i + 1]]) if v not in (None, "")]
        if vals:
            conditions.append({"attribute": pairs[i], "operator": "or", "sign": "equals", "values": vals})
    return json.dumps(conditions) if conditions else None


# Role words in a job title → the seniority and department a people search can filter by. Checked
# in order; the first seniority that matches wins, every department that matches is kept.
_SENIORITY = (
    ("owner_founder", r"\b(owner|founder|co-?founder|proprietor)\b"),
    ("c_level", r"\b(c[a-z]o|chief\b|president|managing director|general manager)\b"),
    ("vp", r"\b(vp|svp|evp|vice[ -]president)\b"),
    ("director", r"\b(director|head of|head)\b"),
    ("manager", r"\b(manager|lead|supervisor)\b"),
    ("intern", r"\b(intern|trainee)\b"),
)
_DEPARTMENT = (
    ("executive", r"\b(ceo|coo|founder|owner|president|managing director|general manager)\b"),
    ("engineering", r"\b(cto|engineer\w*|developer|devops|software)\b"),
    ("product", r"\b(cpo|product)\b"),
    ("sales", r"\b(cro|sales|account executive|business development|bdr|sdr)\b"),
    ("marketing", r"\b(cmo|marketing|growth|brand|seo|content)\b"),
    ("finance", r"\b(cfo|finance|financial|accounting|controller)\b"),
    ("hr", r"\b(chro|hr|human resources|people|talent|recruit\w*)\b"),
    ("operations", r"\b(operations|ops)\b"),
    ("legal", r"\b(legal|counsel|general counsel)\b"),
    ("it", r"\b(cio|it|information technology|security|ciso)\b"),
    ("design", r"\b(design\w*|ux|ui)\b"),
)


def _role_texts(v: Any) -> list[str]:
    items = v if isinstance(v, list) else [v]
    return [str(x).lower() for x in items if x not in (None, "")]


def role_seniority(v: Any) -> list[str] | None:
    """`role_seniority(['CMO', 'VP Marketing'])` → ['c_level', 'vp']: each title's seniority, once."""
    out: list[str] = []
    for text in _role_texts(v):
        hit = next((name for name, rx in _SENIORITY if re.search(rx, text)), None)
        if hit and hit not in out:
            out.append(hit)
    return out or None


def role_department(v: Any) -> list[str] | None:
    """`role_department(['CMO', 'Head of Growth'])` → ['marketing']: every department a title names."""
    out: list[str] = []
    for text in _role_texts(v):
        for name, rx in _DEPARTMENT:
            if re.search(rx, text) and name not in out:
                out.append(name)
    return out or None


def scalar(v: Any) -> Any:
    """A one-element list → its element; anything else unchanged (`['stripe.com']` → 'stripe.com')."""
    return v[0] if isinstance(v, list) and len(v) == 1 else v


def null_if(value: Any, *sentinels: Any) -> Any:
    """Convert declared empty markers to null; retain the original nonempty value."""
    key = value.strip().lower() if isinstance(value, str) else value
    return None if key in sentinels else value


def choose(condition: Any, when_true: Any, when_false: Any) -> Any:
    """Select a value for a request-dependent adapter rule."""
    return when_true if condition else when_false


def e164_digits(v: Any) -> str | None:
    """`+44 7790 606023` or `0044…` → `447790606023`; None for a number not written internationally.

    Digits alone are never trusted: a national `6175551212` reads as a `61` (Australian) number."""
    if not isinstance(v, str):
        return None
    s = v.strip()
    if s.startswith("+"):
        digits = re.sub(r"\D", "", s)
    elif s.startswith("00"):
        digits = re.sub(r"\D", "", s)[2:]
    else:
        return None
    return digits if 7 <= len(digits) <= 15 else None


_PHONE_CHARS = re.compile(r"^\+?[\d\s\-.()]+$")


def dialable_phone(v: Any) -> str | None:
    """Return `v` when it holds enough digits to be a dialable phone number, else None.

    International (`+…` or `00…`): 7–15 digits via `e164_digits`, excluding a `0` country code.
    National (no international prefix): 8–15 digits and standard phone punctuation only, rejecting
    7-digit fragments with no country or area code while keeping valid 8+ digit national numbers."""
    if not isinstance(v, str):
        return None
    s = v.strip()
    if not s or not _PHONE_CHARS.fullmatch(s):
        return None
    if s.startswith("+") or s.startswith("00"):
        digits = e164_digits(s)
        return v if digits is not None and digits[0] != "0" else None
    digits = re.sub(r"\D", "", s)
    return v if 8 <= len(digits) <= 15 else None


# ITU country calling codes are prefix-free: one digit for 1 and 7, these two-digit codes, and
# three digits for every other country.
_CC2 = frozenset({"20", "27", "30", "31", "32", "33", "34", "36", "39", "40", "41", "43", "44", "45", "46",
                  "47", "48", "49", "51", "52", "53", "54", "55", "56", "57", "58", "60", "61", "62", "63",
                  "64", "65", "66", "81", "82", "84", "86", "90", "91", "92", "93", "94", "95", "98"})


def calling_code(v: Any) -> str | None:
    """`+44 7790 606023` → `44`, `+1 617…` → `1`: the country calling code of an international
    number (shared by every country of one plan, so `1` is the US, Canada and the Caribbean)."""
    digits = e164_digits(v)
    if digits is None:
        return None
    if digits[0] in "17":
        return digits[0]
    return digits[:2] if digits[:2] in _CC2 else digits[:3]


def key(obj: Any, name: Any) -> Any:
    """`key(queryParams, 'phone.country_hint')`: one entry by its whole name, for parameter names
    that contain a dot (a path would read it as nesting)."""
    return obj.get(name) if isinstance(obj, dict) and isinstance(name, str) else None


# A national number is trusted only with a country whose numbering plan it fits exactly.
_NATIONAL_PLANS = {"US": ("1", re.compile(r"[2-9]\d{9}")), "CA": ("1", re.compile(r"[2-9]\d{9}"))}


def with_country_code(v: Any, country: Any) -> Any:
    """`6175550142` or `(617) 555-0142` with country `US` → `+16175550142`; anything else comes back unchanged.

    Only national digits (spaces, `-`, `.` and parentheses aside) that fit the plan of a country in
    `_NATIONAL_PLANS` are rewritten."""
    plan = _NATIONAL_PLANS.get(country.strip().upper()) if isinstance(country, str) else None
    digits = re.sub(r"[\s\-.()]", "", v) if isinstance(v, str) else ""
    if plan is None or not plan[1].fullmatch(digits):
        return v
    return f"+{plan[0]}{digits}"


# Calling codes whose national numbers never begin with 0: there a 0 written after the code is the
# national trunk prefix. Italy (39) and the other plans that keep a leading 0 are left out.
_TRUNK_ZERO = frozenset({"27", "31", "32", "33", "41", "43", "44", "46", "49", "61", "64", "91", "353"})


def drop_trunk_zero(v: Any) -> Any:
    """`+330612345678` or `+44 (0)20 7946 0000` → `+33612345678`, `+442079460000`: an international
    number that keeps its national trunk 0 after the country code, rewritten without it. Only for
    the calling codes in `_TRUNK_ZERO`; anything else comes back unchanged."""
    code = calling_code(v)
    if code not in _TRUNK_ZERO:
        return v
    rest = e164_digits(v)[len(code):]
    return f"+{code}{rest[1:]}" if rest.startswith("0") else v


_NANP = re.compile(r"[2-9]\d{2}[2-9]\d{6}")
_NANP_TOLL_FREE = frozenset({"800", "833", "844", "855", "866", "877", "888"})
_EXTENSION = re.compile(r"\s*(?:ext\.?|x|#)\s*\d+\s*$", re.I)


def off_plan(v: Any, country: Any = None) -> bool:
    """True when a number cannot be a subscriber line under the North American plan: without ten
    national digits that fit it (`+1 665 054 7370`, `+1 123 456 7890`), or on the unassigned 555
    exchange (`+1 514 555 5555`). A number is judged when it is written with `+1`, or is bare
    digits beside a `country` of `US` or `CA`; any other number is not this plan's to judge. An
    extension (`x123`, `ext. 4`, `#5`) is left out. Not judged: the 555-0100 to 555-0199 block,
    reserved for examples, and 555 under a toll-free area code."""
    if not isinstance(v, str):
        return False
    v = _EXTENSION.sub("", v)
    digits = e164_digits(v)
    if digits is not None:
        if digits[0] != "1":
            return False
        national = digits[1:]
    elif isinstance(country, str) and country.strip().upper() in _NATIONAL_PLANS:
        national = re.sub(r"[\s\-.()]", "", v)
        if not national.isdigit():
            return False
    else:
        return False
    if not _NANP.fullmatch(national):
        return True
    return national[3:6] == "555" and national[6:8] != "01" and national[:3] not in _NANP_TOLL_FREE


def first_on_plan(items: Any, path: Any) -> str | None:
    """`first_on_plan(phones, 'phoneNumber')`: the first item's number at `path` that `off_plan`
    does not rule out, or None when no item carries one."""
    if not isinstance(items, list) or not isinstance(path, str):
        return None
    for item in items:
        number = get_path(item, path)
        if isinstance(number, str) and number.strip() and not off_plan(number):
            return number
    return None


# An Instagram handle in page text: `instagram.com/<handle>` anywhere, or `@<handle>` on a page that
# mentions Instagram (elsewhere an @ is as likely an X or TikTok handle). Not after a word or a dot, so
# an email address is no handle.
_IG_HANDLE = re.compile(r"(?:instagram\.com/|(?<![\w.@])@)([A-Za-z0-9_](?:[A-Za-z0-9_.]{0,28}[A-Za-z0-9_])?)")
_IG_LINK_ONLY = re.compile(r"instagram\.com/")
# Instagram's own paths, which look like handles after `instagram.com/`.
_IG_RESERVED = {"p", "reel", "reels", "explore", "stories", "accounts", "tv", "about", "developer", "legal",
                "direct", "instagram", "web", "help", "privacy", "terms"}


def current_role(history: Any) -> dict | None:
    """`current_role(workHistory)` — the role a person holds now, from a work history whose items carry
    `dates: {from, to}`: of the roles with no end date the latest started, else the latest started
    of all (someone between jobs keeps their last role). A role with a start date beats one without;
    equal starts, including none at all, keep list order."""
    roles = [r for r in history if isinstance(r, dict)] if isinstance(history, list) else []
    if not roles:
        return None
    def start(r: dict) -> str:
        d = r.get("dates")
        return str((d or {}).get("from") or "") if isinstance(d, dict) or d is None else ""
    def ended(r: dict) -> bool:
        d = r.get("dates")
        return isinstance(d, dict) and bool(d.get("to"))
    pool = [r for r in roles if not ended(r)] or roles
    return max(pool, key=start)  # max keeps the first of equal starts


_LEGAL_SUFFIX = re.compile(r"[\s,]+(?:inc|corp|corporation|co|company|ltd|limited|llc|plc|gmbh|ag|sa)\.?$", re.I)


def main_role(items: Any, headline: Any, name_key: Any, flag: Any = None, *headlines: Any) -> dict | None:
    """`main_role(currentPosition, headline, 'companyName')` — of a person's current positions, the
    one whose company their headline names (`Microsoft` says `Microsoft Corporation`), else the
    first: a chief executive with a board seat lists both as current. With a flag, only the items
    it marks current count: `'is_current'` true, or an end date that reads `Present` (`'endDate'`,
    as text or as `{text}`). A name under either of two keys: `'companyName|company.name'`. Any
    further headlines are tried in order, each when the ones before it name no position."""
    rows = [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []
    def now(r: dict) -> bool:
        mark = get_path(r, str(flag))
        mark = mark.get("text") if isinstance(mark, dict) else mark
        return mark is True or isinstance(mark, str) and mark.strip().lower() == "present"
    if flag is not None:
        rows = [r for r in rows if now(r)]
    def named(r: dict, said: str) -> bool:
        names = [get_path(r, k) for k in str(name_key).split("|")]
        return any(_says(said, n) or _says(said, _LEGAL_SUFFIX.sub("", n) or n)
                   for n in (v.strip() for v in names if isinstance(v, str)) if n)
    said = [h for h in (headline, *headlines) if isinstance(h, str)]
    return next((r for h in said for r in rows if named(r, h)), rows[0] if rows else None)


def flagged(items: Any, *flags: Any) -> dict | None:
    """`flagged(experiences, 'isMatched', 'isCurrent')` — the first object whose first flag is true;
    when none has it, the first whose next flag is true, and so on. None when no flag is set."""
    rows = [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []
    for flag in flags:
        hit = next((r for r in rows if get_path(r, str(flag)) is True), None)
        if hit is not None:
            return hit
    return None


def where(items: Any, path: Any, value: Any) -> list:
    """`where(experienceList, 'endDate', null)` — the objects whose value at `path` is `value`; `null`
    keeps those that lack it."""
    rows = [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []
    return [r for r in rows if _same(get_path(r, str(path)), value)]


def strings(v: Any, path: Any = None) -> list[str] | None:
    """`strings(technologies, 'name')` — a provider's list of names as a list of text: a list of
    strings, a list of objects read at `path`, or one comma-separated string. Blanks and repeats are
    dropped; nothing left gives None."""
    if isinstance(v, str):
        v = v.split(",")
    if not isinstance(v, list):
        return None
    out: list[str] = []
    for item in v:
        if isinstance(item, dict) and path is not None:
            item = get_path(item, str(path))
        if isinstance(item, str) and (t := item.strip()) and t not in out:
            out.append(t)
    return out or None


def past_titles(history: Any) -> list | None:
    """`past_titles(workHistory)` — the titles of the roles a person has left (items whose `dates`
    carry a `to`), latest ended first, each once, at most five: what a profile matched on when its
    current role is something else."""
    roles = [r for r in history if isinstance(r, dict)] if isinstance(history, list) else []
    def to(r: dict) -> str:
        d = r.get("dates")
        return str(d.get("to") or "") if isinstance(d, dict) else ""
    out: list[str] = []
    for r in sorted((r for r in roles if to(r)), key=to, reverse=True):
        t = r.get("title")
        if isinstance(t, str) and t.strip() and t.strip() not in out:
            out.append(t.strip())
    return out[:5] or None


def instagram_handles(results: Any) -> list | None:
    """`instagram_handles(results)` — the Instagram accounts that search results' passages name (a
    directory or list page of creators), one row each in page order, first mention wins: username,
    profile url, the words around the mention as evidence (short: the agent reads every row), and
    the site it came from."""
    if not isinstance(results, list):
        return None
    rows, seen = [], set()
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
            around = " ".join(text[max(0, m.start() - 40):m.end() + 100].split())
            rows.append({"username": handle, "url": f"https://www.instagram.com/{handle}/",
                         "biography": around, "matched_from": host(r.get("url"))})
    return rows


def count_with(items: Any, path: Any) -> int | None:
    """`count_with(people, 'email.value')` → how many rows carry a non-empty value at `path`."""
    if not isinstance(items, list) or not isinstance(path, str):
        return None
    return sum(1 for item in items if get_path(item, path) not in (None, "", [], {}))


_SITE = re.compile(r"(?:^|[\s(])site:([^\s()]+)", re.I)


def host_path(url: str) -> tuple[str, str]:
    """`https://www.a.com/Blog/` -> (`a.com`, `/blog`): a link's host and path, compared lower-cased."""
    from urllib.parse import urlsplit
    u = url.strip()
    parts = urlsplit(u if "//" in u else "//" + u)
    host = (parts.hostname or "").lower().removeprefix("www.")
    return host, parts.path.rstrip("/").lower()


def site_restrictions(q: Any) -> list[tuple[str, str]]:
    """The sites a question restricts results to (`site:stripe.com`, `site:a.com/blog`, several
    joined by OR); a negated `-site:` is not a restriction."""
    if not isinstance(q, str):
        return []
    return [(h, p) for h, p in (host_path(s) for s in _SITE.findall(q)) if h]


def on_site(site: tuple[str, str], link: tuple[str, str]) -> bool:
    """A link is on a site when its host is the site's or a subdomain of it, and a path in the
    restriction prefixes the link's path."""
    (sh, sp), (lh, lp) = site, link
    return (lh == sh or lh.endswith("." + sh)) and (not sp or lp == sp or lp.startswith(sp + "/"))


def comparable_host(value: Any) -> str | None:
    """A single domain a strict filter can compare, without a port or trailing dot."""
    if isinstance(value, str) and "@" in value:
        value = value.rsplit("@", 1)[1]
    h = host(value) if isinstance(value, str) else None
    h = (h or "").split(":")[0].rstrip(".")
    return h if "." in h and "*" not in h and not h.startswith(".") else None


def _breadcrumb_on_site(sites: list[tuple[str, str]], breadcrumb: Any, *, strict: bool = False) -> bool | None:
    """Google display labels can confirm a path but cannot rule one out. Only a complete URL can."""
    if not isinstance(breadcrumb, str) or not breadcrumb.lower().startswith(("https://", "http://")):
        return None
    head, *labels = breadcrumb.split("›")
    token = head.split(maxsplit=1)[0]
    try:
        h, path = host_path(token)
    except ValueError:
        return None
    if not h or "..." in h or "…" in h:
        return None
    if strict:
        h = comparable_host(h)
        if not h:
            return None
    if not any(on_site((sh, ""), (h, path)) for sh, _ in sites):
        return False
    if any(on_site(site, (h, path)) for site in sites):
        return True
    if "..." in breadcrumb or "…" in breadcrumb or "%" in path or head.strip() != token:
        return None
    if labels:
        display_path = path + "/" + "/".join(label.strip().strip("/").lower() for label in labels)
        return True if any(on_site(site, (h, display_path)) for site in sites) else None
    return False if path else None


def result_on_site(sites: list[tuple[str, str]], url: Any, breadcrumb: Any = None, *, strict: bool = False) -> bool | None:
    """Judge the destination, leaving an opaque redirect unchecked. A Google /goto link carries
    the destination only in the leading URL of the result's breadcrumb."""
    if not isinstance(url, str) or not url:
        return None
    try:
        h, path = host_path(url)
    except ValueError:
        return None
    if h == "google.com" and (path == "/goto" or path.startswith("/goto/")):
        return _breadcrumb_on_site(sites, breadcrumb, strict=strict)
    if "/url?" in url and (strict or path == "/url"):
        return None
    if strict:
        h = comparable_host(h)
        if not h or "%" in url:
            return None
    return any(on_site(site, (h, path)) for site in sites)


def no_result_on_site(q: Any, rows: Any) -> bool:
    """True when the question restricts results to sites (`site_restrictions`) and not one row's
    link is on any of them (`on_site`). A question with no `site:`, no rows, or no row with a
    readable link is never judged."""
    if not isinstance(rows, list) or not rows:
        return False
    sites = site_restrictions(q)
    if not sites:
        return False
    off_site = False
    for row in rows:
        if isinstance(row, dict):
            link = next((row[k] for k in ("url", "link", "href") if isinstance(row.get(k), str) and row[k]), None)
            match = result_on_site(sites, link, row.get("breadcrumb"))
            if match is True:
                return False
            if match is False:
                off_site = True
    return off_site


_QUOTED = re.compile(r'"([^"]{2,})"|\u201c([^\u201d]{2,})\u201d')


def _fold(text: str) -> str:
    """Lowercase, accents stripped, punctuation to spaces: `Café-Société` and `cafe societe` meet."""
    import unicodedata
    t = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())


def _strings(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [s for x in v.values() for s in _strings(x)]
    if isinstance(v, list):
        return [s for x in v for s in _strings(x)]
    return []


def quoted_absent(q: Any, rows: Any) -> bool:
    """True when the question quotes phrases (`"Dolby Family Ventures"`) and the rows do not answer
    them, judged on each row's text (title, snippet, link: every string the row carries), compared
    without case, accents or punctuation. With one quoted phrase, or when quoted phrases are joined by
    an explicit `OR` (either is asked for), that is when not one row mentions any of them. With two or
    more quoted phrases and no `OR`, every phrase is asked for, so it is when no single row mentions
    all of them. A phrase the search operator excludes (`-"careers"`,
    `-intitle:"jobs"`) is not asked for. A question with no quoted phrase, or no rows, is never judged."""
    if not isinstance(q, str) or not isinstance(rows, list) or not rows:
        return False
    phrases = [_fold(m.group(1) or m.group(2)) for m in _QUOTED.finditer(q)
               if not re.search(r"\S*$", q[:m.start()]).group().startswith("-")]
    phrases = [p for p in phrases if p]
    if not phrases:
        return False
    texts = [" " + _fold(" ".join(_strings(r))) + " " for r in rows if isinstance(r, dict)]
    if not texts:
        return False
    if len(set(phrases)) > 1 and not re.search(r"(?<!\S)OR(?!\S)", _QUOTED.sub(" ", q)):
        return not any(all(" " + p + " " in t for p in phrases) for t in texts)
    return not any(" " + p + " " in t for p in phrases for t in texts)


_LOCALE_SEGMENT = re.compile(r"[a-z]{2}(?:[-_][a-z]{2})?")


def lost_path(requested: Any, final: Any) -> bool:
    """True when the page asked for had a path but the provider ended on the site's home page: the
    root, or one locale segment (`/`, `/en`, `/en-us/`). A provider that reports where it finally
    read the page names both fields in its miss rule, so a redirect to a storefront or a sign-in
    root is not taken for the page. Missing either address is never a loss."""
    from urllib.parse import urlsplit
    if not isinstance(requested, str) or not isinstance(final, str) or not requested or not final:
        return False
    asked = [s for s in urlsplit(requested).path.split("/") if s]
    ended = [s for s in urlsplit(final).path.split("/") if s]
    if not asked or len(ended) > 1:
        return False
    if ended and not _LOCALE_SEGMENT.fullmatch(ended[0].lower()):
        return False
    return len(asked) > len(ended)


def http_error(v: Any) -> bool:
    """True when `v` is an HTTP error status, 400 to 599 (an int or a numeric string). A provider that
    answers 200 while reporting the TARGET's own status in the body names that field in its miss rule,
    so the target's error page is not an extracted page."""
    try:
        return 400 <= int(v) <= 599
    except (TypeError, ValueError):
        return False


def x_post_id(v: Any) -> str | None:
    """`https://x.com/jack/status/20` (or twitter.com, `/i/web/status/`) → `20`; bare digits pass."""
    if isinstance(v, int) and not isinstance(v, bool):
        return str(v)
    if not isinstance(v, str) or not v.strip():
        return None
    v = v.strip()
    if v.isdigit():
        return v
    m = re.search(r"(?:x|twitter)\.com/(?:[^/?#]+|i/web)/status(?:es)?/(\d+)", v, re.I)
    return m.group(1) if m else None


def linkedin_job_id(v: Any) -> str | None:
    """`linkedin.com/jobs/view/software-engineer-at-pave-4310512612/`, `.../jobs/view/4442669023`
    or a `currentJobId=` search link → the numeric job id; bare digits pass."""
    if isinstance(v, int) and not isinstance(v, bool):
        return str(v)
    if not isinstance(v, str) or not v.strip():
        return None
    v = v.strip()
    if v.isdigit():
        return v
    if not re.search(r"linkedin\.com/", v, re.I):
        return None
    m = re.search(r"[?&]currentJobId=(\d+)", v) or re.search(r"/jobs/view/(?:[^/?#]*-)?(\d+)(?:[/?#]|$)", v)
    return m.group(1) if m else None


_IG_SHORTCODE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def instagram_post_url(v: Any) -> str | None:
    """`DPwhVB-jo9k` → `https://www.instagram.com/p/DPwhVB-jo9k/`; None unless the value is a bare
    shortcode, so a URL or other text sent as `shortcode` is never written into a URL."""
    if not isinstance(v, str):
        return None
    v = v.strip()
    return f"https://www.instagram.com/p/{v}/" if _IG_SHORTCODE.fullmatch(v) else None


def reddit_post_id(v: Any) -> str | None:
    """`reddit.com/r/rust/comments/1w38wm2/...`, `redd.it/1w38wm2`, `1w38wm2` or `t3_1w38wm2` →
    `t3_1w38wm2`, the post's fullname."""
    if not isinstance(v, str) or not v.strip():
        return None
    v = v.strip()
    m = (re.search(r"reddit\.com/(?:r/[^/]+/)?comments/([a-z0-9]+)", v, re.I)
         or re.search(r"redd\.it/([a-z0-9]+)", v, re.I) or re.fullmatch(r"(?:t3_)?([a-z0-9]{4,12})", v, re.I))
    return f"t3_{m.group(1).lower()}" if m else None


_URL = re.compile(r"(?:https?:)?//\S+|www\.\S+", re.I)
_WALL_READ_MAX = 20_000    # characters of text: a wall is never this long, so a longer page is not read further
_WALL_SCAN_MAX = 256_000   # characters plus one per node, links and markup included, before the page is left unjudged
_WALL_NODES_MAX = 50_000   # values visited, strings or not, before the page is left unjudged
_WALL_URL_MAX = 4096       # a longer string is not a bare link
_WALL_CHARS_MAX = 1000     # a wall page is short: past this, a phrase is the page talking about it
_WALL_GENERIC_WORDS = 25   # two common phrases decide only on a page this short, or a real page saying them stays a page
_WALL_GENERIC_ONE = 15     # one common phrase decides only on a page shorter still
# Said only by an interstitial (a captcha or a browser check standing in for the page).
_WALL_PHRASES = tuple(_fold(p) for p in (
    "verify you are human", "verify that you are human", "verifying you are human",
    "confirm you are human", "confirm you are a human", "prove you are human",
    "recaptcha requires verification", "complete the captcha", "solve the captcha",
    "checking your browser", "pardon our interruption", "complete the security check",
    "needs to review the security of your connection", "click the button below to continue shopping"))
# Also said by real pages (a profile with a sign-in line, a form with "I'm not a robot").
_WALL_GENERIC = tuple(_fold(p) for p in (
    "are you a robot", "not a robot", "human verification", "security checkpoint", "verify your browser",
    "attention required", "access to this page has been denied", "you have been blocked", "request was blocked",
    "access denied", "access restricted", "enable javascript", "enable js", "javascript is disabled",
    "javascript is required", "turn on javascript", "enable cookies", "cookies are disabled",
    "cookies must be enabled", "accept cookies to continue", "sign in to continue", "log in to continue",
    "login to continue", "sign in to view", "log in to view", "sign up to view", "join to view",
    "create an account to", "create a free account to", "you must be logged in", "please log in",
    "please sign in"))
_WALL_SECONDARY = (_fold("forgot password"),)   # counted only beside a common phrase, never alone


def _wall_page_one(page: Any, budget: list[int]) -> bool:
    parts, size = [], 0
    stack = [iter((page,))]
    while stack:
        v = next(stack[-1], _MISSING)
        if v is _MISSING:
            stack.pop()
            continue
        budget[0] += 1
        budget[1] += len(v) + 1 if isinstance(v, str) else 1
        if budget[0] > _WALL_NODES_MAX or budget[1] > _WALL_SCAN_MAX:
            return False
        if isinstance(v, (dict, list)):
            if budget[0] + len(v) > _WALL_NODES_MAX:   # every item would be visited: stop before it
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
    text = f" {_fold(raw)} "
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
        if not page or len(page) > _WALL_NODES_MAX:
            return False
        budget = [0, 0]
        return all(_wall_page_one(item, budget) for item in page)
    return _wall_page_one(page, [0, 0])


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
    return any(_ERROR_LINE.fullmatch(_fold(line)) for line in lines)


def _field_empty(v: Any, budget: list[int]) -> bool:
    if v in (None, "", [], {}):
        return True
    if isinstance(v, str):
        if not v[0].isspace():
            return False
        budget[1] += len(v) + 1
        return budget[1] <= _WALL_SCAN_MAX and v.isspace()
    if isinstance(v, list):
        for x in v:
            budget[0] += 1
            if budget[0] > _WALL_NODES_MAX:
                return False
            if x is None or x == "":
                continue
            if not isinstance(x, str) or not x[0].isspace():
                return False
            budget[1] += len(x) + 1
            if budget[1] > _WALL_SCAN_MAX or not x.isspace():
                return False
        return True
    return False


def pages_miss(pages: Any, *fields: str) -> bool:
    """True when `pages` has no usable page: not a non-empty list, or every item is empty across
    `fields`, a wall page, or (when an arg is written `requested->final`) a `lost_path` redirect.
    Shares one wall_page scan budget across the batch and leaves oversized batches unjudged."""
    if not isinstance(pages, list) or not pages:
        return True
    if len(pages) > _WALL_NODES_MAX:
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
        if not _wall_page_one(item, budget):
            return False
        if budget[0] > _WALL_NODES_MAX or budget[1] > _WALL_SCAN_MAX:
            return False
    return budget[0] <= _WALL_NODES_MAX and budget[1] <= _WALL_SCAN_MAX


def starts_with(v: Any, prefix: Any) -> bool:
    return isinstance(v, str) and prefix is not None and v.startswith(str(prefix))


TRANSFORMS = {"values": values, "get": get_path, "null_if": null_if, "choose": choose, "split_first": split_first, "split_last": split_last, "after": after, "one_place": one_place, "join": join, "phrase": phrase, "or_text": or_text, "platform_sites": platform_sites, "platform_words": platform_words, "platform_profiles": platform_profiles, "person_page": person_page, "account_url": account_url, "people_category": people_category, "people_text": people_text, "place": place, "texts": texts, "has_type": has_type, "of_type": of_type, "year": year, "iso_time": iso_time, "linkedin_size": linkedin_size, "usd": usd, "finest": finest, "address_country": address_country, "len": length,
              "assistant_text_block": assistant_text_block,
              "dfs_country": dfs_country, "dfs_keyword": dfs_keyword, "dfs_keyword_text": dfs_keyword_text,
              "dfs_location": dfs_location, "seranking_source": seranking_source, "lower": lower, "upper": upper,
              "list": as_list, "first": first, "union": union, "items": items, "objs": objs, "conds": conds, "all_of": all_of, "add": add, "industry_v1": industry_v1, "industry_v1_all": industry_v1_all, "hunter_industry": hunter_industry, "hunter_industry_all": hunter_industry_all,
              "leadocean_industry": leadocean_industry, "leadocean_industry_all": leadocean_industry_all, "places": places, "long_words": long_words, "ampersand": ampersand, "semicolons": semicolons, "slug": slug, "size_bands": size_bands, "company_text": company_text, "tca_filters": tca_filters, "at_least": at_least, "at_most": at_most, "ceil_to": ceil_to, "zero_based": zero_based,
              "linkedin_handle": linkedin_handle, "linkedin_url": linkedin_url,
              "x_post_id": x_post_id, "linkedin_job_id": linkedin_job_id, "reddit_post_id": reddit_post_id,
              "instagram_post_url": instagram_post_url,
              "email_domain": email_domain, "host": host, "fmt": fmt, "obj": obj, "tca_filter": tca_filter, "csv": csv, "country_name": country_name, "country_code": country_code, "country_alpha2": country_alpha2, "country_alpha3": country_alpha3,
              "e164_digits": e164_digits, "dialable_phone": dialable_phone, "key": key, "starts_with": starts_with, "http_error": http_error, "wall_page": wall_page, "pages_miss": pages_miss, "lost_path": lost_path, "no_result_on_site": no_result_on_site, "quoted_absent": quoted_absent, "with_country_code": with_country_code,
              "count_with": count_with, "role_seniority": role_seniority, "role_department": role_department,
              "error_page": error_page, "drop_trunk_zero": drop_trunk_zero, "off_plan": off_plan, "first_on_plan": first_on_plan,
              "scalar": scalar, "instagram_handles": instagram_handles, "current_role": current_role, "main_role": main_role, "flagged": flagged, "where": where, "strings": strings, "past_titles": past_titles}

_CALL = re.compile(r"^(\w+)\((.*)\)$")
_DIV = re.compile(r"^(.+?)\s*/\s*(\d+(?:\.\d+)?)$")
_CMP = re.compile(r"^(.+?)\s*(==|!=)\s*(.+)$")


def _literal(tok: str):
    t = tok.strip()
    if t == "null":
        return None
    if t == "[]":
        return []
    if t in ("true", "false"):
        return t == "true"
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "'\"":
        return t[1:-1]
    try:
        return float(t) if "." in t else int(t)
    except ValueError:
        return _MISSING


def _same(a: Any, b: Any) -> bool:
    return a == b and isinstance(a, bool) is isinstance(b, bool)


def evaluate(expr: str, doc: Any) -> Any:
    """Evaluate one adapter expression against `doc` (the provider body, or the contract input)."""
    e = expr.strip()
    m = _CMP.match(e)
    if m and not _CALL.match(e):
        left, op, right = m.groups()
        lv = evaluate(left, doc)
        rv = _literal(right)
        if rv is _MISSING:
            rv = evaluate(right, doc)
        same = _same(lv, rv)
        return same if op == "==" else not same
    m = _DIV.match(e)
    if m and not _CALL.match(e):
        v = evaluate(m.group(1), doc)
        return (float(v) / float(m.group(2))) if isinstance(v, (int, float)) else None
    m = _CALL.match(e)
    if m:
        name, args = m.group(1), _split_args(m.group(2))
        if name == "choose" and len(args) == 3:
            return evaluate(args[1], doc) if evaluate(args[0], doc) else evaluate(args[2], doc)
        vals = [evaluate(a, doc) for a in args]
        if name == "coalesce":
            # First non-empty value, else the LAST argument: `coalesce(x, []) == []` must hold
            # when x is missing or empty, or the miss rule written that way never fires.
            return next((v for v in vals if v not in (None, "", [])), vals[-1] if vals else None)
        fn = TRANSFORMS.get(name)
        if fn is None:
            raise ValueError(f"unknown transform {name!r}")
        return fn(*vals)
    lit = _literal(e)
    if lit is not _MISSING and (not re.match(r"^[A-Za-z_]", e) or e in ("null", "true", "false")):
        return lit
    return get_path(doc, e)


_PATH_STEP = re.compile(r"[A-Za-z_][\w-]*(?:\[\d+\])?|\[\d+\]")


def parse(expr: str) -> None:
    """Raise ValueError unless `evaluate` reads `expr` as written: every call names a known
    transform, every path is dotted steps, and the parentheses balance."""
    e = expr.strip() if isinstance(expr, str) else ""
    if not e:
        raise ValueError(f"empty expression {expr!r}")
    m = _CMP.match(e)
    if m and not _CALL.match(e):
        left, _, right = m.groups()
        parse(left)
        if _literal(right) is _MISSING:
            parse(right)
        return
    m = _DIV.match(e)
    if m and not _CALL.match(e):
        parse(m.group(1))
        return
    m = _CALL.match(e)
    if m:
        name, args = m.group(1), m.group(2)
        if name != "coalesce" and name not in TRANSFORMS:
            raise ValueError(f"unknown transform {name!r} in {expr!r}")
        depth = 0
        for ch in args:
            depth += {"(": 1, ")": -1}.get(ch, 0)
            if depth < 0:
                break
        if depth:
            raise ValueError(f"unbalanced parentheses in {expr!r}")
        for arg in _split_args(args):
            parse(arg)
        return
    if _literal(e) is not _MISSING and (not re.match(r"^[A-Za-z_]", e) or e in ("null", "true", "false")):
        return
    if e != "." and not all(_PATH_STEP.fullmatch(step) for step in e.split(".")):
        raise ValueError(f"not a path, literal or call: {expr!r}")


def _split_args(s: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur)
    return [a.strip() for a in out]
