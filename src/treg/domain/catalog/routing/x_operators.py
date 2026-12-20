"""Inline X search operators in a routed `q`, checked against the posts a child returned.

Routed `treg.x.search.posts` passes `q` to the child as written. A child may answer posts that do
not satisfy the operators the caller wrote inline (`since:`, `until:`, `min_faves:`,
`-filter:retweets`, `-filter:replies`, a quoted phrase), and any nonempty list ends the route as a
hit. This module only reads the query and the rows: it names how many returned posts fail each
operator it can check, so the route can disclose that on `_treg`. It never drops, reorders or
rewrites rows, and it never changes the query.

Only checks a post's own fields can decide are made. A post whose fields do not let a check decide
(no readable date, no text) is counted as unchecked for that operator, never as failing.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

_DATE_OP = re.compile(r'(?<!\S)(-?)(since|until):(\d{4}-\d{2}-\d{2})(?!\S)')
_MIN_FAVES = re.compile(r'(?<!\S)(-?)min_faves:(\d+)(?!\S)')
_FILTER = re.compile(r'(?<!\S)(-?)filter:(retweets|replies|nativeretweets)(?!\S)', re.I)
_QUOTED = re.compile(r'(?:(?<!\S)|(?<=\())(-?)"([^"]+)"')
# Operators this check does not evaluate. When one appears, the query's Boolean structure is not
# judged, and quoted phrases are not checked either (they may sit inside an OR group).
_OTHER_OP = re.compile(
    r'(?<!\S)-?(?:from|to|since_time|until_time|since_id|max_id|min_retweets|min_replies|lang|'
    r'filter|include|list|url|conversation_id|card_name|near|within|geocode|place|place_country|'
    r'point_radius|retweets_of):', re.I)


def _fold(text: str) -> str:
    # Keep letters and digits of every script (Japanese, Cyrillic, ...), dropping only accents and
    # punctuation, so a phrase in a non-Latin script is still compared.
    t = unicodedata.normalize("NFKD", text).casefold()
    t = "".join(c for c in t if not unicodedata.combining(c))
    return " ".join("".join(c if c.isalnum() else " " for c in t).split())


def _unspaced(phrase: str) -> bool:
    """True when the phrase has a letter from a script written without spaces between words."""
    return any(unicodedata.category(c) == "Lo" and (ord(c) > 0x2E7F or 0x0E00 <= ord(c) <= 0x0EFF or 0x1000 <= ord(c) <= 0x109F
                or 0x1780 <= ord(c) <= 0x17FF) for c in phrase)


def parse(q: Any) -> dict[str, Any] | None:
    """The checkable operators written inline in `q`, or None when there are none."""
    if not isinstance(q, str) or not q.strip():
        return None
    ops: dict[str, Any] = {"since": [], "until": [], "min_faves": [], "no_retweets": False,
                           "no_replies": False, "phrases": [], "unchecked": []}
    # Operators, OR and parentheses are read outside quoted phrases only: text inside quotes is
    # literal and is checked as a phrase.
    bare = _QUOTED.sub(" ", q)
    for neg, name, value in _DATE_OP.findall(bare):
        try:
            day = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError:
            continue
        if neg:
            ops["unchecked"].append(f"-{name}:{value}")
        else:
            ops[name].append((f"{name}:{value}", day))
    for neg, n in _MIN_FAVES.findall(bare):
        (ops["unchecked"].append(f"-min_faves:{n}") if neg else ops["min_faves"].append((f"min_faves:{n}", int(n))))
    for neg, kind in _FILTER.findall(bare):
        kind = kind.lower()
        if not neg:
            ops["unchecked"].append(f"filter:{kind}")
        elif kind == "replies":
            ops["no_replies"] = True
        else:
            ops["no_retweets"] = True
    structured = bool(_OTHER_OP.search(_FILTER.sub(" ", _DATE_OP.sub(" ", _MIN_FAVES.sub(" ", bare))))) or bool(
        re.search(r"(?<!\S)OR(?!\S)|[()]", bare))
    # With OR or parentheses, any operator may sit in one branch only, so no operator is judged
    # as a constraint every returned post must meet.
    branchy = bool(re.search(r"(?<!\S)OR(?!\S)|[()]", bare))
    for neg, phrase in _QUOTED.findall(q):
        if neg:
            ops["unchecked"].append(f'-"{phrase}"')
        elif structured:
            ops["unchecked"].append(f'"{phrase}"')
        elif _fold(phrase):
            ops["phrases"].append((f'"{phrase}"', _fold(phrase)))
        else:
            ops["unchecked"].append(f'"{phrase}"')
    if branchy:
        for key in ("since", "until", "min_faves"):
            ops["unchecked"].extend(label for label, _ in ops[key])
            ops[key] = []
        if ops["no_retweets"]:
            ops["unchecked"].append("-filter:retweets")
        if ops["no_replies"]:
            ops["unchecked"].append("-filter:replies")
        ops["no_retweets"] = ops["no_replies"] = False
    if structured:
        ops["unchecked"].append("boolean grouping")
    if not (ops["since"] or ops["until"] or ops["min_faves"] or ops["no_retweets"]
            or ops["no_replies"] or ops["phrases"] or ops["unchecked"]):
        return None
    return ops


def _post_time(row: dict) -> datetime | None:
    for key in ("createdUtc", "created_utc"):
        v = row.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            try:
                return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, UTC)
            except (OverflowError, OSError, ValueError):
                return None
    for key in ("created_at", "createdAt", "created"):
        v = row.get(key)
        if isinstance(v, str) and v:
            try:
                d = parsedate_to_datetime(v)
            except (TypeError, ValueError):
                try:
                    d = datetime.fromisoformat(v.replace("Z", "+00:00"))
                except ValueError:
                    return None
            return d.replace(tzinfo=UTC) if d.tzinfo is None else d.astimezone(UTC)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            try:
                return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, UTC)
            except (OverflowError, OSError, ValueError):
                return None
    return None


def _likes(row: dict) -> int | None:
    for key in ("likeCount", "favorites", "favorite_count", "likes", "like_count"):
        v = row.get(key)
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            return v
        if isinstance(v, str) and v.isdigit():
            return int(v)
    return None


def _text(row: dict) -> str | None:
    for key in ("text", "full_text", "fullText"):
        v = row.get(key)
        if isinstance(v, str):
            return v
    return None


def _is_retweet(row: dict) -> bool | None:
    text = _text(row)
    if text is not None and text.lstrip().startswith("RT @"):
        return True
    for key in ("retweetedPost", "retweeted_tweet", "retweeted_status"):
        if row.get(key):
            return True
    return False if text is not None else None


def _is_reply(row: dict) -> bool | None:
    for key in ("isReply", "is_reply"):
        if isinstance(row.get(key), bool):
            return row[key]
    for key in ("inReplyToId", "in_reply_to_status_id", "in_reply_to_status_id_str"):
        if key in row:
            return bool(row[key])
    return None


def check(q: Any, posts: Any) -> dict[str, Any] | None:
    """How many returned posts fail each checkable operator inline in `q`. None when `q` has no
    operator this check reads, or when there are no posts."""
    ops = parse(q)
    if ops is None or not isinstance(posts, list):
        return None
    rows = [p for p in posts if isinstance(p, dict)]
    if not rows:
        return None
    results: list[dict[str, Any]] = []
    failing_rows: set[int] = set()

    def tally(label: str, verdicts: list[bool | None]) -> None:
        failing = sum(1 for v in verdicts if v is False)
        unchecked = sum(1 for v in verdicts if v is None)
        failing_rows.update(i for i, v in enumerate(verdicts) if v is False)
        results.append({"operator": label, "failing": failing,
                        **({"unchecked": unchecked} if unchecked else {})})

    for label, day in ops["since"]:
        tally(label, [None if (t := _post_time(r)) is None else t >= day for r in rows])
    for label, day in ops["until"]:
        # X's `until:D` keeps posts before D 00:00 UTC.
        tally(label, [None if (t := _post_time(r)) is None else t < day for r in rows])
    for label, n in ops["min_faves"]:
        tally(label, [None if (v := _likes(r)) is None else v >= n for r in rows])
    if ops["no_retweets"]:
        tally("-filter:retweets", [None if (v := _is_retweet(r)) is None else not v for r in rows])
    if ops["no_replies"]:
        tally("-filter:replies", [None if (v := _is_reply(r)) is None else not v for r in rows])
    for label, phrase in ops["phrases"]:
        verdicts = []
        for r in rows:
            text = _text(r)
            # A post shown only as a link (an X Article) carries its text elsewhere: not judged.
            if text is None or not text.strip() or re.fullmatch(r"\s*https://x\.com/i/article/\d+\s*", text):
                verdicts.append(None)
            else:
                folded = _fold(text)
                if _unspaced(phrase):
                    # Scripts written without spaces: match the phrase inside the text, ignoring
                    # spaces.
                    verdicts.append(phrase.replace(" ", "") in folded.replace(" ", ""))
                else:
                    verdicts.append(f" {phrase} " in f" {folded} ")
        tally(label, verdicts)
    if not results and not ops["unchecked"]:
        return None
    return {"posts": len(rows), "failing": len(failing_rows), "operators": results,
            **({"unchecked": list(dict.fromkeys(ops["unchecked"]))} if ops["unchecked"] else {})}
