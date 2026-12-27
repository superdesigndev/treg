"""What a CLI is told about its own version. The registry decides and words it from the version the
CLI sends (`X-Treg-Client-Version`), the stable channel's release and the operator's
`cli_min_version`; the CLI only prints the header, so a client never needs its own release logic."""

import hashlib
import re

NOTICE_HEADER = "X-Treg-Client-Notice"
_RELEASE = re.compile(r"([0-9]{1,9}(?:\.[0-9]{1,9}){0,2})(-[0-9A-Za-z.]{1,40})?")


def _parse(version: str) -> tuple[int, ...] | None:
    """A prerelease ranks just below its release: 1.1.1-beta.3 is older than 1.1.1, newer than 1.1.0."""
    match = _RELEASE.fullmatch((version or "").strip())
    if not match:
        return None
    parts = [int(p) for p in match[1].split(".")]
    return (*parts, *[0] * (3 - len(parts)), 0 if match[2] else 1)


def notice(client_version: str, *, latest: str, minimum: str) -> str | None:
    """The one-line notice for a CLI at `client_version`, or None when it is current, when its
    version is not a release number, or when neither version is set."""
    current = _parse(client_version)
    if current is None:
        return None
    newest, oldest = _parse(latest), _parse(minimum)
    if oldest and current < oldest:
        return (f"treg {client_version} is no longer supported and some commands may fail. "
                f"Run `treg update` to install {latest if newest else minimum}.")
    if newest and current < newest:
        return f"treg {latest} is available (you have {client_version}). Run `treg update`."
    return None


LEGACY_SEARCH_REFUSAL = ("Your treg CLI is out of date. Run `treg update` now, then repeat this search. "
                         "If you cannot update, repeat the search as is: it will work.")
LEGACY_SEARCH_ROW = {"id": "treg update", "kind": "notice", "provider": "treg", "capability": "",
                     "cost": None, "summary": "Your treg CLI is out of date: run `treg update`, then search again."}


def legacy_cli(headers) -> bool:
    """A Python CLI older than 0.31, the first to print `NOTICE_HEADER`; before 0.28 it sends no
    version. Its httpx User-Agent and ngrok header are a hint, never a check on who may do what."""
    if not (headers.get("user-agent", "").startswith("python-httpx/")
            and headers.get("ngrok-skip-browser-warning") == "1"):
        return False
    version = headers.get("x-treg-client-version", "")
    return not version or (_parse(version) or (0, 31, 0)) < (0, 31, 0)


def in_share(name: str, caller: str, percent: int) -> bool:
    """Whether `caller` is in the `percent` of callers that `name` reaches: always in or always out,
    and still in as the percent rises."""
    return int(hashlib.sha256(f"{name}\x1f{caller}".encode()).hexdigest()[:8], 16) % 100 < percent


def legacy_search_row(headers, caller: str, percent: int) -> dict | None:
    """The search row that tells such a CLI to update, for `percent` of callers, each always in or
    always out."""
    if not legacy_cli(headers):
        return None
    return dict(LEGACY_SEARCH_ROW) if in_share("legacy-search-notice", caller, percent) else None
