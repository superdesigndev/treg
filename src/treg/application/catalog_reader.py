"""Who reads the catalog's open answers, which show a signed-in reader a little more than anyone
else: its own values for a row, the hub its team may see, and how much of a daily free is left.

Each surface says who reads from what it trusts. HTTP reads the request it received
(`of_headers`); MCP names the member its bearer proves. Nothing reads a reader from a request it
did not receive itself."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from .call.intake import META_HEADER
from .call.resolve import END_USER_HEADER


@dataclass(frozen=True)
class CatalogReader:
    # The credential the reader sent, "" for none: a treg token, an `Authorization: Bearer` one,
    # a dashboard session.
    token: str = ""
    bearer: str = ""
    session: str = ""
    # The team the reader names, "" for the one its credential implies.
    org: str = ""
    # It reads as one end user of the team (`X-Treg-End-User`, blank included).
    end_user: bool = False
    # It sends caller tags (`X-Treg-Meta`).
    tagged: bool = False

    @property
    def credential(self) -> str:
        return self.token or self.bearer

    @property
    def anonymous(self) -> bool:
        return not (self.credential or self.session)

    @classmethod
    def of_headers(cls, headers: Mapping[str, str], cookies: Mapping[str, str] | None = None) -> CatalogReader:
        """The reader of a request that carries `headers` (any casing) and `cookies`."""
        named = {key.lower(): value for key, value in headers.items()}
        authorization = named.get("authorization", "")
        return cls(
            token=named.get("x-treg-token", ""),
            bearer=authorization[7:].strip() if authorization.lower().startswith("bearer ") else "",
            session=(cookies or {}).get("treg_session", ""),
            org=named.get("x-treg-org", ""),
            end_user=END_USER_HEADER.lower() in named,
            tagged=bool(str(named.get(META_HEADER) or "").strip()),
        )
