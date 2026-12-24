"""Response models for the sign-in and identity routes."""

from pydantic import BaseModel


class EmailCodeSent(BaseModel):
    sent: bool
    email: str
    dev_code: str | None = None


class SignedIn(BaseModel):
    token: str
    email: str


class TokensRevoked(BaseModel):
    token: str
    email: str
    revoked: bool


class Ok(BaseModel):
    ok: bool


class CliLoginStarted(BaseModel):
    login_id: str
    code: str


class CliLoginPoll(BaseModel):
    """`status` is `pending` until the login is approved; then the token, once, with no `status`."""

    status: str | None = None
    token: str | None = None
    email: str | None = None
    active_org: str | None = None


class GitHubDeviceStarted(BaseModel):
    login_id: str
    user_code: str
    verification_uri: str
    interval: int
    expires_in: int


class GitHubDevicePoll(BaseModel):
    """`status` is `pending` (with a new `interval` when GitHub asks to slow down) or `ok`."""

    status: str
    interval: int | None = None
    email: str | None = None
    token: str | None = None


class CliOrg(BaseModel):
    slug: str
    name: str
    role: str
    suspended: bool
    tool_count: int
    personal: bool


class CliOrgs(BaseModel):
    email: str | None
    orgs: list[CliOrg]


class CliApproved(BaseModel):
    ok: bool
    email: str
    active_org: str | None


class Me(BaseModel):
    email: str
    onboarded: bool
    github: bool
    avatar_url: str | None
    uploads: bool
    intercom_user_hash: str | None = None
    signup_credit: str | None = None
    org_id: int | None = None
    org: str | None = None
    role: str | None = None


class CliToken(BaseModel):
    token: str
    email: str
    org: str | None
    default_key_id: int | None
    default_key_state: str | None
