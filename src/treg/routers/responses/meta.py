"""Open deployment facts (`/meta`), the CLI release manifest (`/cli/latest`) and hosted media."""

from __future__ import annotations

from pydantic import BaseModel


class PausedProvider(BaseModel):
    display_name: str
    message: str


class ReferralReward(BaseModel):
    referrer_micro: int
    referred_micro: int


class Meta(BaseModel):
    """What the dashboard needs to render shareable snippets and notice a new deploy."""

    public_url: str
    github: bool
    google: bool
    app_version: str
    treg_version: str
    posthog_key: str | None
    posthog_host: str | None
    intercom_app_id: str | None
    hub: bool
    paused_providers: dict[str, PausedProvider]
    referral: ReferralReward


class CliRelease(BaseModel):
    """Where a CLI on this platform fetches the channel's release and the files that verify it.
    The `mirror_*` files and the archive's `sha256` come together, only when a mirror is set."""

    version: str
    channel: str
    os: str
    arch: str
    archive: str
    url: str
    checksums_url: str
    signature_url: str
    sha256: str | None = None
    mirror_url: str | None = None
    mirror_checksums_url: str | None = None
    mirror_signature_url: str | None = None


class HostedMedia(BaseModel):
    url: str
    token: str
    content_type: str
    size: int
    expires_at: str
