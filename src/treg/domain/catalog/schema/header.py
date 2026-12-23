"""An endpoint file's header, modelled strictly."""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator, Field

from .base import Model, field
from .common import CeilingParam, Json, ParamSpec

class Source(Model):
    x_kind = "C"
    docs: str | None = None
    openapi: str | None = None
    curated: str | None = None
    ingested: str | None = None
    method: str | None = None
    llms: str | None = None
    rate_card: str | None = None
    spec_urls: list[str] | None = None


FORBIDDEN_DEFAULTS = frozenset({"host", "auth", "credential", "base_url", "hosts"})


def _defaults(value: dict[str, Json]) -> dict[str, Json]:
    if forbidden := sorted(FORBIDDEN_DEFAULTS & value.keys()):
        raise ValueError(f"defaults may not hold {', '.join(forbidden)}: placement is provider-only")
    if nulls := sorted(k for k, v in value.items() if v is None):
        raise ValueError(f"defaults may not hold null ({', '.join(nulls)}): there is nothing to opt out of")
    return value


Defaults = Annotated[dict[str, Json], AfterValidator(_defaults)]


class EndpointFile(Model):
    """The facts a provider states once, and the `defaults:` its rows inherit."""

    provider: str
    source: Source | None = field(kind="C")
    proposed_capabilities: dict[str, str] | None = field(kind="C", min_length=1)
    proposed_people_data: dict[str, bool] | None = field(kind="C", min_length=1)
    endpoints: list[dict[str, Json]] = field(..., min_length=1)
    pricing_url: str | None = None
    limits: str | None = None
    cache: str | dict[str, Json] | None = None
    async_: dict[str, Json] | None = Field(default=None, alias="async")
    ceiling_param: CeilingParam | None = None
    client_header: str | None = None
    partner_header: str | None = None
    queryParams: dict[str, ParamSpec] | None = None
    response_retention: str | None = None
    defaults: Defaults | None = None


