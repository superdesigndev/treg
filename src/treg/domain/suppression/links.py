"""Direct result links in a job's status answer: a link to the result file on the provider's own
server, which the caller opens without treg, so treg never checks that file. Enforce mode replaces
each such link a row declares (`result_links`) with a note naming the tool that reads the same
result through treg (docs/context/architecture/suppression.md)."""
from __future__ import annotations

import json
from collections.abc import Iterator, Sequence

from ... import jsonspans


def note(read_with: str | None) -> str:
    """The text that stands where a link was."""
    then = f"Read it with {read_with}." if read_with else "Read it through treg."
    return ("treg removed this link: this job's result can name people, and treg checks people data "
            f"only when it comes through treg. {then}")


def replace(text: str, paths: Sequence[str], instead: str) -> tuple[str, int]:
    """`text` with every string at each dotted path (through any list on the way) replaced by
    `instead`, every other byte as it was, and how many were replaced. Text that is not JSON comes
    back unchanged."""
    try:
        json.loads(text)
    except ValueError:
        return text, 0
    start = jsonspans.skip(text, 0)
    end = len(text.rstrip())
    spans = sorted({span for path in paths
                    for span in _strings(text, start, end, tuple(path.split(".")))
                    if json.loads(text[span[0]:span[1]]) != instead})
    if not spans:
        return text, 0
    written = json.dumps(instead, ensure_ascii=False)
    pieces, done = [], 0
    for at, until in spans:
        pieces += text[done:at], written
        done = until
    return "".join((*pieces, text[done:])), len(spans)


def _strings(text: str, at: int, end: int, keys: tuple[str, ...]) -> Iterator[tuple[int, int]]:
    """(start, end) of every JSON string at `keys` below the value at `at`."""
    first = text[at]
    if first == "[":
        for start, until, _ in jsonspans.elements(text, at):
            yield from _strings(text, start, until, keys)
    elif not keys:
        if first == '"':
            yield at, end
    elif first == "{":
        for key, _, start, until in jsonspans.members(text, at)[0]:
            if key == keys[0]:
                yield from _strings(text, start, until, keys[1:])
