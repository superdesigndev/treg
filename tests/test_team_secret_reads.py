"""A read of `secret` that can return an end user's connection is listed here, or it fails.

Team code reads through `domain/connections/team_secrets.py`, which leaves those connections out."""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "treg"
READ = re.compile(r"(?:\bselect|\.get|\baliased)\(\s*(?:[\w.]+,\s*)*Secret\b")

ALLOWED = {
    "domain/connections/team_secrets.py": 2,         # the helper itself
    "application/end_users.py": 2,                   # the end users' own pages
    "application/connect.py": 7,                     # an end user's own connect and Page choice
    "application/call/resolve.py": 1,                # the connection of the end user a call names
    "application/call/service.py": 1,                # bound secrets, checked against that end user
    "application/credential_reencrypt.py": 1,        # re-encryption covers every row
    "routers/admin.py": 3,                           # staff reads, no token material
}


def test_every_unfiltered_read_of_secret_is_listed():
    found = {}
    for path in SRC.rglob("*.py"):
        if n := len(READ.findall(path.read_text())):
            found[str(path.relative_to(SRC))] = n
    assert found == ALLOWED, "read a team's credentials with select_team_secrets / get_team_secret"
