"""Response models for the first-run onboarding routes."""

from pydantic import BaseModel


class DemoTeammate(BaseModel):
    name: str
    email: str
    role: str


class DemoTeam(BaseModel):
    org: str
    org_id: int
    name: str
    reused: bool
    teammates: list[DemoTeammate]
    tool: str


class Onboarded(BaseModel):
    onboarded: bool


class DemoReset(BaseModel):
    removed: list[str]


class FirstTeam(BaseModel):
    """`created` is false, with no other keys, when the account already had its first run.
    `campaign_credit_micro` is set only when a promo campaign funded the new team."""

    created: bool
    org: str | None = None
    org_id: int | None = None
    name: str | None = None
    role: str | None = None
    token: str | None = None
    campaign_credit_micro: int | None = None
    signup_credit: str | None = None


class SeededTool(BaseModel):
    tool: str
    reused: bool


class AcceptedTeammate(BaseModel):
    email: str
    role: str
