"""The registry data model — minimal on purpose (don't invent extra nouns).

Multi-tenancy (orgs) shape: an **Org** is the tenant that owns resources; a **User** is a
global identity; a **Membership** links a user to an org with a role and IS where the caller's
token lives (a token = a (user, org) pair). Secrets/tools/bundles/call records carry `org_id`,
so every list/call/mutation is scoped to the caller's org.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Annotated

from pydantic import NaiveDatetime
from sqlalchemy import BigInteger, Boolean, JSON, CheckConstraint, Column, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import deferred
from sqlmodel import Field, SQLModel

# SQLModel 0.0.45+ rejects naive datetime binds unless fields are annotated with NaiveDatetime.
# Our schema is intentionally TIMESTAMP WITHOUT TIME ZONE (migration 0017), and `_now()` returns
# naive UTC. This alias makes every datetime field and query bind work under the new validation.
NaiveUTC = Annotated[datetime, NaiveDatetime]

# Role ordering for gates (owner > admin > member > viewer).
# viewer = read + call only (cannot register/manage); member+ can register tools/secrets/skills.
ROLE_RANK = {"viewer": 0, "member": 1, "admin": 2, "owner": 3}


def _now() -> datetime:
    # Naive UTC (drop tzinfo): our datetime columns are TIMESTAMP WITHOUT TIME ZONE, and Postgres
    # (asyncpg) rejects a tz-aware value into a naive column. The rest of the app already stores +
    # compares naive UTC; keep models consistent. SQLite is lax, so this only bites on Postgres.
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Org(SQLModel, table=True):
    """A tenant (team). Owns secrets/tools/bundles; resources are scoped by `org_id`.
    Verified sign-in creates only a user; the user explicitly creates or joins a team.
    """

    # Stripe's payment-method events name only the card. Partial: most teams never save one.
    __table_args__ = (Index("ix_org_stripe_default_pm", "stripe_default_pm",
                            postgresql_where=text("stripe_default_pm IS NOT NULL"),
                            sqlite_where=text("stripe_default_pm IS NOT NULL")),)

    id: int | None = Field(default=None, primary_key=True)
    name: str
    slug: str = Field(index=True, unique=True)
    # The slug before the last rename. Signed team keys, `~/.treg` and MCP pins carry the slug, so
    # the old one keeps resolving (see access.resolve_org) instead of revoking every copied key.
    # ponytail: one alias only; a second rename overwrites it. An alias table if that ever bites.
    previous_slug: str | None = Field(default=None, index=True)
    suspended: bool = Field(default=False)  # a suspended org's members are locked out (403)
    demo: bool = Field(default=False)  # a demo team seeded by onboarding: labeled and one-click removable
    # Retained unused column (`org.public_demo` is NOT NULL without a server default).
    public_demo: bool = Field(default=False)
    # Hosts an end user may be sent back to after connecting an account through this team's connect
    # link (exact host, https only). Null or empty: no return redirect, the callback page says done.
    connect_return_hosts: list | None = Field(
        default=None, sa_column=Column("connect_return_hosts", JSON, nullable=True))
    # Prepaid balance in micro-USD (1e-6 USD), MATERIALIZED as sum(CreditBlock.remaining) minus the
    # open Holds. It exists as a column, not a query, because it is the hot-path spend gate: one
    # conditional UPDATE against this integer is what stops concurrent agent calls racing past zero
    # (see money.reserve). Only `domain/money` may write it.
    balance_micro: int = Field(default=0, sa_type=BigInteger)
    # "Committed since midnight UTC": everything settled today plus everything still held from
    # today - the number the fail-closed daily cap is checked against on EVERY metered call. Kept
    # here, in the same UPDATE that moves the balance, because the equivalent aggregate over
    # `ledgerentry` cost a scan of the platform's whole day per call and emptied the API pool
    # (revision 0022). Written ONLY by domain/money; `spent_today_day` says which UTC day the
    # counter belongs to, and a movement on a later day resets it.
    spent_today_micro: int = Field(default=0, sa_column=Column("spent_today_micro", BigInteger, nullable=False, server_default="0"))
    spent_today_day: date | None = Field(default=None)

    # Stripe billing (see application/billing.py; NO card data ever lands here).
    # The org's Stripe Customer. Created lazily on the first top-up and reused forever after, because
    # it is what carries the saved payment method — a second customer would silently orphan the card.
    stripe_customer_id: str | None = Field(default=None, index=True)
    # The saved card to charge off-session, as a Stripe PaymentMethod id (`pm_…`). An OPAQUE REFERENCE,
    # not card data: treg never sees a PAN, so there is nothing here to leak beyond a token that only
    # works with our own secret key. Null = no card on file → auto-top-up cannot be armed.
    stripe_default_pm: str | None = Field(default=None)
    # When the payer chose that card, as the Stripe event's `created` time (Unix seconds), so a
    # choice delivered late never replaces a newer one. Null = chosen before treg recorded it.
    stripe_default_pm_at: int | None = Field(default=None, sa_type=BigInteger)
    # Auto-top-up: refill the balance without a human when it dips below the threshold. Off unless the
    # org explicitly turned it on AND recorded consent — an off-session charge with no mandate is an
    # unauthorized charge under PSD2/SCA, so `autotopup_consented_at` gates the charge, not the UI.
    autotopup_enabled: bool = Field(default=False)
    autotopup_threshold_micro: int = Field(default=0, sa_type=BigInteger)   # 0 = "use the configured default"
    autotopup_amount_micro: int = Field(default=0, sa_type=BigInteger)      # 0 = "use the configured default"
    autotopup_monthly_cap_micro: int = Field(default=0, sa_type=BigInteger)  # 0 = no monthly cap
    # How many automatic charges may run in one hour after a SUCCESSFUL one (0 = the configured
    # default). Part of the mandate the team agreed to, so it is stored next to the amounts.
    autotopup_max_per_hour: int = Field(default=0)
    # WHEN the org agreed to the threshold/amount it is being charged on. The MIT mandate: a compliance
    # record, which is why it is a timestamp and not a boolean — "they ticked a box at some point" is
    # not defensible in a dispute, "they agreed on 2026-07-30T11:02Z" is.
    autotopup_consented_at: NaiveUTC | None = Field(default=None)
    # Why auto-top-up turned itself OFF (e.g. "authentication_required", "max_attempts"). Non-null is
    # the banner the dashboard shows: a silent disable is how an org discovers its agents are broken.
    autotopup_disabled_reason: str | None = Field(default=None)
    # Cross-instance cooldown: the DB, not a process-local lock, is what stops two web workers (or a
    # burst of concurrent calls) from firing two charges as the balance crosses the threshold.
    autotopup_last_attempt_at: NaiveUTC | None = Field(default=None)
    autotopup_failures: int = Field(default=0)  # CONSECUTIVE failures; a success resets it to 0
    # A PaymentIntent that needs the cardholder present (3DS). Kept so the dashboard can offer an
    # on-session "finish this payment" link instead of starting a fresh charge the bank will re-decline.
    autotopup_recovery_pi: str | None = Field(default=None)

    # Caller tags & spend ceiling (see application/call/intake.py `_parse_call_meta` and
    # application/call/reserve.py `_enforce_tag_budgets`).
    # Which keys of the X-Treg-Meta bag this team may set budgets on. DECLARED rather than arbitrary
    # because each one is an indexed lookup on every proxied call and a row per value per call —
    # a team budgeting on `session` would write an aggregate row per conversation. Bounded at 3.
    budget_dims: list | None = Field(default=None, sa_column=Column("budget_dims", JSON, nullable=True))
    # The ONE dimension that scopes idempotency. Retry partitioning cannot generalize: a call tagged
    # `customer=a, workspace=b` has no principled answer for which of them partitions its keys.
    primary_dim: str = Field(default="customer")
    # This team's own ceiling on daily spend from treg's keys, in micro-USD. 0 = use the deployment
    # default. The EFFECTIVE cap is min(this, the platform ceiling): a team may lower it freely, and
    # raising it past the ceiling is refused — which makes that a conversation with us rather than an
    # env-var edit that lifts the blast-radius rail for every team at once.
    daily_cap_micro: int = Field(default=0, sa_type=BigInteger)
    # The daily spend limit every member and agent gets unless their own row sets one. NULL = none.
    # Owners and admins never inherit it (governance/budgets.member_daily_spend_cap).
    member_daily_spend_cap_micro: int | None = Field(default=None, sa_type=BigInteger)

    # Google Ads attribution (see adsconv.py).
    # The click that produced this team, captured as a first-party cookie on landing and persisted
    # here at signup. Kept for the life of the team: a top-up weeks later still attributes to it.
    ad_gclid: str | None = Field(default=None)
    # Which mutually-exclusive Google click-id field ad_gclid contains. NULL means a legacy GCLID.
    ad_click_id_type: str | None = Field(default=None)  # gclid | gbraid | wbraid
    ad_click_at: NaiveUTC | None = Field(default=None)
    ad_landing: str | None = Field(default=None)  # utm_content — the landing page id (p1…p5)
    # Traffic-source attribution (see web/sitetrack.js).
    # First-touch `utm_*` + referring host, captured as the first-party `treg_utm` cookie on the
    # visitor's FIRST page and persisted here at signup, in both signup doors. Answers "how many
    # teams did campaign X bring, and did they call anything" — a question the Google-only
    # `ad_*` columns above cannot. Set once, never overwritten; NULL = organic/unknown.
    utm_source: str | None = Field(default=None)
    utm_medium: str | None = Field(default=None)
    utm_campaign: str | None = Field(default=None)
    utm_term: str | None = Field(default=None)
    utm_content: str | None = Field(default=None)
    utm_referrer: str | None = Field(default=None)  # referring hostname, e.g. botdirectory.ai
    # Set ONCE, by a guarded UPDATE in the /call/ handler. Deliberately not derived from CallRecord:
    # audit.py sheds rows past its queue bound, so a derived value undercounts exactly under load.
    first_call_at: NaiveUTC | None = Field(default=None)

    created_at: NaiveUTC = Field(default_factory=_now)
    # Opt-OUT of overflow (docs/context/ops/capacity.md): when treg's own account for a provider is
    # out, a metered call may be served through a treg-owned aggregator account on the same endpoint.
    # Default allowed (disclosed via X-Treg-Served-Via); a team that must not have its requests
    # relayed through a third party sets this (`treg org overflow off`). Stored as the opt-out so the
    # column default is the plain `false` in Python — and LAST in the class, because alembic's
    # add_column appends, keeping create_all test schemas aligned with the migrated shape.
    platform_overflow_disabled: bool = Field(default=False)
    # The team has opted out of the archive (docs/context/architecture/archive.md, "Opting out"):
    # none of its calls is answered from or recorded into the archive. A timestamp rather than a
    # flag because the moment the team objected is the processing record. Appended last, like the
    # column above, so create_all schemas match the migrated shape.
    archive_opt_out_at: NaiveUTC | None = Field(default=None)
    # The team's picture: a media key (`img/team_avatar/<sha256>.webp`) in the public media bucket, or
    # NULL for initials. Set by owners and admins through `application.images`. Appended last.
    avatar_key: str | None = Field(default=None)
    # Opt-OUT of the own-key fallback (proxy-model.md "Own-key fallback"): when the team's own key
    # fails a catalog call (401, 402, 403, 429), the call is sent once more on treg's key and
    # charged to the balance. Default allowed; a team that must never spend its balance for a
    # call its own key failed sets this. Appended last, like the columns above.
    own_key_fallback_disabled: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false")))
    # Whether the team may connect its own customers and call as them (end-user-connections.md).
    # Only a super-admin changes it: those customers consent to treg's own apps. Appended last.
    end_users_enabled: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false")))
    # The providers those customers may connect. Null or empty: none. Only a super-admin changes it.
    end_user_providers: list | None = Field(
        default=None, sa_column=Column("end_user_providers", JSON, nullable=True))
    # Of those, the ones the team turned off itself.
    end_user_providers_off: list | None = Field(
        default=None, sa_column=Column("end_user_providers_off", JSON, nullable=True))
    # What every end user gets per UTC day, unless their own row says otherwise. NULL = no limit.
    end_user_daily_cap_micro: int | None = Field(default=None, sa_type=BigInteger)
    end_user_calls_per_day: int | None = Field(default=None)
    # When the team was first served a free call (`<id>:free`), which leaves no CallRecord and never
    # sets `first_call_at`: the ads conversion reads that one as a call on the paid path. Set once.
    # NULL also for a team whose free calls all came before this column. Appended last.
    first_free_call_at: NaiveUTC | None = Field(default=None)
    # Opt-OUT of the public skills (public-skills.md, "A team can turn them off"). Appended last.
    public_skills_disabled: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false")))
    # A call gateway runs this team's calls and spends its balance, so treg runs none (gateway.md).
    # Written only by `domain/gateway.py`, with the team's `GatewayTeam` row. Appended last.
    on_gateway: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false")))


class OrgFlowControlVersion(SQLModel, table=True):
    """Stored Org control snapshots; no call-path reader or publisher is attached yet."""

    __table_args__ = (
        CheckConstraint("version > 0", name="ck_orgflowcontrolversion_version"),
        CheckConstraint(
            "publish_status IN ('unpublished', 'pending', 'published', 'failed')",
            name="ck_orgflowcontrolversion_publish_status",
        ),
        CheckConstraint(
            "length(trim(created_by)) > 0 AND "
            "(published_by IS NULL OR length(trim(published_by)) > 0)",
            name="ck_orgflowcontrolversion_actors",
        ),
        CheckConstraint("length(trim(reason)) > 0", name="ck_orgflowcontrolversion_reason"),
        CheckConstraint(
            "publish_status != 'published' OR "
            "(published_by IS NOT NULL AND published_at IS NOT NULL)",
            name="ck_orgflowcontrolversion_published",
        ),
        Index("ix_orgflowcontrolversion_publish_status", "publish_status", "org_id", "version"),
    )
    org_id: int = Field(primary_key=True)  # Org existence is validated by the management writer.
    version: int = Field(primary_key=True)
    # Required full snapshot. The management writer must validate its schema and append versions;
    # this storage model does not itself prevent updates to config or allocate version numbers.
    config: dict = Field(sa_column=Column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"),
        nullable=False,
    ))
    publish_status: str = Field(default="unpublished", sa_column=Column(
        String, nullable=False, server_default="unpublished",
    ))
    created_by: str
    published_by: str | None = Field(default=None)
    reason: str
    created_at: NaiveUTC = Field(default_factory=_now)
    published_at: NaiveUTC | None = Field(default=None)


class RouteRuleVersion(SQLModel, table=True):
    """Saved route rule sets (docs/context/architecture/route-rules.md). The private admin is the
    only writer; workers read the published snapshot from Redis, never this table."""

    __table_args__ = (
        CheckConstraint("version > 0", name="ck_routeruleversion_version"),
        CheckConstraint("review_status IN ('draft', 'approved', 'rejected')",
                        name="ck_routeruleversion_review_status"),
        CheckConstraint("publish_status IN ('unpublished', 'pending', 'published', 'failed')",
                        name="ck_routeruleversion_publish_status"),
        CheckConstraint("length(trim(created_by)) > 0 AND length(trim(reason)) > 0",
                        name="ck_routeruleversion_created"),
        CheckConstraint(
            "review_status = 'draft' OR (reviewed_by IS NOT NULL AND length(trim(reviewed_by)) > 0"
            " AND reviewed_at IS NOT NULL)",
            name="ck_routeruleversion_reviewed"),
        CheckConstraint("publish_status = 'unpublished' OR review_status = 'approved'",
                        name="ck_routeruleversion_publish_approved"),
        CheckConstraint(
            "publish_status != 'published' OR "
            "(published_by IS NOT NULL AND length(trim(published_by)) > 0 AND published_at IS NOT NULL)",
            name="ck_routeruleversion_published"),
        Index("ix_routeruleversion_publish_status", "publish_status", "version"),
    )
    version: int = Field(sa_column=Column(Integer, primary_key=True, autoincrement=False))
    config: dict = Field(sa_column=Column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"),
        nullable=False,
    ))
    reason: str
    created_by: str
    created_at: NaiveUTC = Field(default_factory=_now)
    review_status: str = Field(default="draft", sa_column=Column(
        String, nullable=False, server_default="draft",
    ))
    reviewed_by: str | None = Field(default=None)
    reviewed_at: NaiveUTC | None = Field(default=None)
    review_note: str | None = Field(default=None)
    publish_status: str = Field(default="unpublished", sa_column=Column(
        String, nullable=False, server_default="unpublished",
    ))
    published_by: str | None = Field(default=None)
    published_at: NaiveUTC | None = Field(default=None)


class User(SQLModel, table=True):
    """A global identity (one email/login). Identity ONLY — the token and role live on
    Membership, so one person in two orgs has two memberships (two tokens), one User.
    """

    id: int | None = Field(default=None, primary_key=True)
    email: str = Field(index=True, unique=True)
    # Only an inbox proof or a provider-verified email can set this. Admin-visible invitation
    # codes are not email proofs.
    email_verified_at: NaiveUTC | None = Field(default=None)
    # Consumed atomically with the signup grant; survives leaving/deleting every team.
    # The DB default is false so pre-upgrade users and old writers never gain a fresh claim.
    signup_promo_available: bool = Field(
        default=True, sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    is_superadmin: bool = Field(default=False)  # cross-tenant platform admin (see /admin/*)
    suspended: bool = Field(default=False)  # suspended users cannot authenticate
    # Bumped to revoke every token this user holds at once (session cookie + CLI tokens). Signed
    # credentials carry the token_version they were minted at; a mismatch = revoked.
    token_version: int = Field(default=0)
    onboarded: bool = Field(default=False)  # has completed OR skipped first-run onboarding (don't re-offer)
    demo: bool = Field(default=False)  # a fake teammate seeded into a demo team (can't log in; excluded from stats)
    # This person's referral code (`treg.to/?ref=<code>`). On the USER, not the Org, because a person
    # refers a friend — and because anyone may create unlimited orgs, so a per-org code would hand the
    # same human unlimited codes to farm with. NULL until they open the Referrals page; minted lazily
    # so we never generate codes for the majority who never look. See domain/referrals.py.
    referral_code: str | None = Field(default=None, index=True, unique=True)
    referral_affiliate: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    referral_affiliate_version: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")),
    )
    created_at: NaiveUTC = Field(default_factory=_now)
    # This person's picture: a media key (`img/user_avatar/<sha256>.webp`) in the public media bucket, or
    # NULL for initials. Set by the person themselves through `application.images`. Appended last.
    avatar_key: str | None = Field(default=None)
    # When this person turned lifecycle email off (`application.lifecycle_email`). Appended last.
    lifecycle_email_off_at: NaiveUTC | None = Field(default=None)
    # The tool that started this person's signup when it named itself (`treg login --github --source
    # <slug>`), set once when the user is created; empty otherwise. Sponsor pools can be limited to it.
    signup_source: str = Field(default="", sa_column=Column(String, nullable=False, server_default=""))
    # When this person said not to be offered reviews (`application.review_offers`). Appended last.
    review_offers_off_at: NaiveUTC | None = Field(default=None)


class PeopleSuppression(SQLModel, table=True):
    """A person who asked treg never to return their contact details: one identifier per row, kept
    only as HMAC digests of its normalized forms (`domain.suppression`), never the address itself. A
    phone has more than one form: `digest` keys its full international number and `extra_digests`
    the others. The entries of one opt-out request share a random `request_id`; an entry added alone,
    and the key-check row, have the empty one. One `keycheck` row is no person: it proves which key
    wrote the list. Written only by `application.suppression`; the call runtime reads every digest
    into memory."""

    id: int | None = Field(default=None, primary_key=True)
    kind: str                                     # email | phone | linkedin | keycheck (one row)
    digest: str                                   # hex HMAC-SHA256 of the normalized value; "keycheck" on that row
    extra_digests: str = Field(default="")        # a phone's other keys, space-separated; the key-check digest
    note: str = Field(default="")                 # why (staff words); never the identifier
    source: str = Field(default="staff")          # who added it: staff
    added_by: str = Field(default="")             # the staff member's email
    request_received_at: NaiveUTC | None = Field(default=None)
    created_at: NaiveUTC = Field(default_factory=_now)
    # The opt-out request this entry came with: random, holds nothing about the person. Appended last.
    request_id: str = Field(default="", sa_column_kwargs={"server_default": ""})
    __table_args__ = (UniqueConstraint("kind", "digest", "request_id",
                                       name="uq_peoplesuppression_kind_digest_request"),)


class SignupPromoClaim(SQLModel, table=True):
    """The signup gift, claimed once per inbox (`promotions.promo_inbox`), not per address.

    The primary key arbitrates aliases racing for one mailbox; the row is staged with the
    user-level claim and the grant, so a failed grant leaves no row. `user_id` has no FK and
    the row outlives the user, so deleting an account never frees its inbox for another gift.
    """

    inbox: str = Field(primary_key=True)
    user_id: int
    created_at: NaiveUTC = Field(default_factory=_now)


class Membership(SQLModel, table=True):
    """Links a User to an Org with a role, and carries that pairing's token.
    The caller presents a token; we store only its SHA-256 hash. Access = "are you a member
    of the org that owns this?" (+ role for destructive actions).
    """

    __table_args__ = (UniqueConstraint("user_id", "org_id", name="uq_membership_user_org"),)

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    role: str = Field(default="member")  # owner | admin | member | viewer
    token_hash: str = Field(index=True)
    # Who minted this membership (agents name their creating admin; "" for people who came through
    # a login door or invite — the invite itself records invited_by).
    created_by: str = Field(default="")
    # For an agent promoted from the observed roster: "member-email|runtime" (e.g.
    # "sam@x.dev|claude-code"). The observed-agents view excludes this pair while the agent lives —
    # the detected row "became" this agent — and revoking the agent naturally resurfaces it.
    promoted_from: str = Field(default="")
    webhook_url: str | None = Field(default=None)  # health alerts for this member's org POST here
    # Per-user, per-day usage cap for this org (counts proxy calls + local + server runs). -1 = unlimited
    # (the default — nobody is capped until an admin sets a limit). See governance/usage.enforce_daily_cap.
    daily_call_cap: int = Field(default=-1)
    # The number that cap is checked against: usage events the gate has admitted since midnight
    # UTC, and which UTC day it belongs to. Taken with ONE conditional UPDATE per capped call, so
    # the check costs no count over `callrecord` and the cap is exact rather than "a few extra
    # slip through". Only
    # capped members are counted; the roster's `used_today` still reads the journal.
    calls_today: int = Field(default=0, sa_column=Column("calls_today", Integer, nullable=False, server_default="0"))
    calls_today_day: date | None = Field(default=None)
    # This member's daily spend limit on treg's keys, in micro-USD. NULL = follow the team default
    # (`Org.member_daily_spend_cap_micro`), -1 = no limit, 0 or more = this limit.
    daily_spend_cap_micro: int | None = Field(default=None, sa_type=BigInteger)
    # NULL grants all tools. A list grants only named team tools, skills and catalog entries.
    tool_access: list | None = Field(default=None, sa_column=Column("tool_access", JSON, nullable=True))
    # Per-member PROJECT scope: NULL = the whole org (the default); a JSON list of project IDS = the
    # only projects whose tools this member may use. IDs, not slugs, so the hot-path check stays a pure
    # set test (no id→slug query per call) and a project rename can't strand an access list.
    # Composes with tool_access as AND - see governance.access._project_allowed.
    project_access: list | None = Field(default=None, sa_column=Column("project_access", JSON, nullable=True))
    # May this member use the LOCAL run tier (`treg run --local`, the grant)? False → server runs only.
    local_run_enabled: bool = Field(default=True)
    # A token minted for ONE tag value - `{"customer": "cust_A"}` - typically because it runs on
    # that customer's own machine. The pin WINS over the request header for the dimensions it names
    # (see application/call/intake.py `_parse_call_meta`): otherwise whoever holds the token could
    # retag their calls and walk straight out of their own budget, which is the entire point of
    # giving them a scoped token. NULL = unpinned.
    pinned_tags: dict | None = Field(default=None, sa_column=Column("pinned_tags", JSON, nullable=True))
    created_at: NaiveUTC = Field(default_factory=_now)


class EnterpriseSSO(SQLModel, table=True):
    """One team's enterprise sign-in entitlement and its external organization."""

    org_id: int = Field(primary_key=True, foreign_key="org.id")
    plan: str = Field(default="sso")  # sso | sso_directory
    subscription_status: str = Field(default="pending")
    stripe_subscription_id: str | None = Field(default=None, index=True, unique=True)
    stripe_event_created: int = Field(default=0)
    checkout_token: str | None = Field(default=None)
    checkout_pending_until: int = Field(default=0)
    checkout_url: str | None = Field(default=None)
    cancel_at_period_end: bool = Field(default=False)
    workos_org_id: str | None = Field(default=None, index=True, unique=True)
    connection_id: str | None = Field(default=None)
    directory_id: str | None = Field(default=None)
    directory_active: bool = Field(default=False)
    directory_event_ms: int = Field(default=0, sa_type=BigInteger)
    workos_cleanup_completed_at: NaiveUTC | None = Field(default=None)
    # Switched on only after a successful test sign-in; then other login doors cannot enter this team.
    enforced: bool = Field(default=False)
    created_at: NaiveUTC = Field(default_factory=_now)


class EnterpriseSSOIdentity(SQLModel, table=True):
    """Stable IdP subject for one human in one customer connection."""

    __table_args__ = (
        UniqueConstraint("org_id", "profile_id", name="uq_enterprise_sso_profile"),
        UniqueConstraint("org_id", "user_id", name="uq_enterprise_sso_user"),
        UniqueConstraint("org_id", "idp_id", name="uq_enterprise_sso_idp"),
    )

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    profile_id: str
    idp_id: str
    connection_id: str
    directory_user_id: str | None = Field(default=None, index=True)
    active: bool = Field(default=True)
    manually_blocked: bool = Field(default=False)
    membership_created_by_sso: bool = Field(default=False)
    created_at: NaiveUTC = Field(default_factory=_now)


class EnterpriseSSOBlock(SQLModel, table=True):
    """Minimal team access decision, independent of a replaceable WorkOS connection."""

    __table_args__ = (UniqueConstraint("org_id", "user_id", name="uq_enterprise_sso_block_user"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    user_id: int = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    created_at: NaiveUTC = Field(default_factory=_now)


class EnterpriseSSOEvent(SQLModel, table=True):
    """Processed WorkOS event id; webhook redelivery must be harmless."""

    id: str = Field(primary_key=True)
    created_at: NaiveUTC = Field(default_factory=_now)


class EnterpriseSSOAudit(SQLModel, table=True):
    """Durable team access evidence without emails or IdP profile data."""

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    event: str
    actor_user_id: int | None = None
    subject_user_id: int | None = None
    from_role: str | None = None
    to_role: str | None = None
    created_at: NaiveUTC = Field(default_factory=_now, index=True)


class EnterpriseDirectoryUser(SQLModel, table=True):
    """Directory roster and deactivation state, including people who have never signed in."""

    __table_args__ = (UniqueConstraint("org_id", "directory_user_id", name="uq_enterprise_directory_user"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    directory_user_id: str
    directory_id: str
    idp_id: str
    email: str
    active: bool = Field(default=True)
    last_event_ms: int = Field(default=0, sa_type=BigInteger)


class ApiKey(SQLModel, table=True):
    """One credential control record for a human or scoped-agent membership.

    Hash-backed credentials keep only ``key_hash``. A default human record controls the stable
    signed identity credential and therefore has no hash. ``membership_id`` becomes NULL when the
    membership is removed; the saved identity label keeps audit and Activity readable.
    """

    __table_args__ = (
        Index(
            "uq_apikey_default_membership",
            "membership_id",
            unique=True,
            postgresql_where=text("kind = 'default_human'"),
            sqlite_where=text("kind = 'default_human'"),
        ),
        Index(
            "uq_apikey_current_agent_membership",
            "membership_id",
            unique=True,
            postgresql_where=text("kind = 'agent' AND state IN ('active', 'disabled')"),
            sqlite_where=text("kind = 'agent' AND state IN ('active', 'disabled')"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    membership_id: int | None = Field(default=None, foreign_key="membership.id", index=True)
    identity_label: str = Field(default="", index=True)
    kind: str = Field(index=True)  # default_human | additional_human | legacy_human | agent
    name: str
    safe_prefix: str | None = Field(default=None)
    key_hash: str | None = Field(default=None, index=True, unique=True)
    # Corporate SSO proof at issuance for long-lived team credentials.
    sso_org_id: int | None = Field(default=None)
    state: str = Field(default="active", index=True)  # active | disabled | revoked
    # Signed Default keys carry this per-team generation. Rotating increments it so only that
    # membership's previously issued Default token stops working; no replacement row is needed.
    default_generation: int = Field(default=0)
    created_by: str = Field(default="")
    created_at: NaiveUTC = Field(default_factory=_now)
    last_used_at: NaiveUTC | None = Field(default=None)
    disabled_at: NaiveUTC | None = Field(default=None)
    revoked_at: NaiveUTC | None = Field(default=None)
    deleted_at: NaiveUTC | None = Field(default=None)
    replacement_key_id: int | None = Field(default=None)


class ApiKeyEvent(SQLModel, table=True):
    """Append-only key administration audit. It never contains complete secret material."""

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    key_id: int = Field(foreign_key="apikey.id", index=True)
    actor_email: str = Field(default="", index=True)
    identity_label: str = Field(default="")
    action: str = Field(index=True)
    created_at: NaiveUTC = Field(default_factory=_now)


class Invite(SQLModel, table=True):
    """A one-time invite code (no email server yet). An admin creates it and shares the code
    (Slack/DM); the invitee redeems it and mints their own org-scoped token. (Used by PR2.)

    TWO secrets: `code_hash` is the admin-visible out-of-band code (returned from
    POST /orgs/{id}/invites so it can be relayed via Slack/DM); `email_token_hash` travels only in
    the invite email's link. Neither signs anyone in: the code names the invite for a signed-in
    invitee, and the link only prefills the invitee's address on the login page.
    """

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    email: str = Field(index=True)
    role: str = Field(default="member")
    code_hash: str = Field(index=True)
    email_token_hash: str | None = Field(default=None, index=True)  # the emailed link's lookup key (see docstring)
    status: str = Field(default="pending")  # pending | accepted | revoked
    invited_by: str = Field(default="")  # inviter email (audit)
    expires_at: NaiveUTC | None = Field(default=None)  # one-time AND time-bounded; None = never
    # Access to seed onto the membership when this invite is accepted (requirement: set access at invite
    # time, modify later). NULL grants all tools. A list grants team names and catalog entries.
    tool_access: list | None = Field(default=None, sa_column=Column("tool_access", JSON, nullable=True))
    # NULL = the whole org; a list of project IDS = the projects to scope them to (see Membership).
    project_access: list | None = Field(default=None, sa_column=Column("project_access", JSON, nullable=True))
    local_run_enabled: bool = Field(default=True)
    # Where the invitee lands after sign-in — a shared detail page ("/app/skills/<name>") when the
    # invite was minted from a share, else NULL for the plain dashboard. Path-only, validated on create.
    landing: str | None = Field(default=None)
    created_at: NaiveUTC = Field(default_factory=_now)


# SQLite gives a rowid alias only to a column declared exactly INTEGER PRIMARY KEY.
_AUDIT_ID = BigInteger().with_variant(Integer(), "sqlite")


_REQUEST_TEXT = Column("request_text", Text, nullable=True)


class CallRecord(SQLModel, table=True):
    """Audit: who called which tool, in which org, when, with what result. Written off the
    request path (fire-and-forget) so it never adds latency to a proxied call.
    """

    # Partial index: the archive report counts cached=true rows (twice per refresh) over a large
    # table; without this it is two full scans per panel poll. Partial because hits are a sliver
    # of rows.
    __table_args__ = (Index("ix_callrecord_cached_true", "cached",
                            postgresql_where=text("cached"), sqlite_where=text("cached")),
                      # The panel's per-endpoint event feed: "this endpoint's newest 30 calls".
                      # Without the pair, the planner walks the WHOLE table backward via the
                      # primary key, testing endpoint_id row by row. With it, the same question
                      # is a 30-row index read.
                      Index("ix_callrecord_endpoint_id_id", "endpoint_id", "id"),
                      # EVERY question asked of this table is "… since <time>". Without
                      # `created_at` in an index the planner picks an index for the other column
                      # and filters the date in memory, reading an endpoint's or an org's whole
                      # history to answer a bounded time-window question.
                      #
                      # That load saturates the API pool: the three pools bulkhead
                      # CONNECTIONS, not the one database's CPU, so a scan of this table makes
                      # every 3 ms request query queue behind it until `pool_timeout` fires and
                      # callers get `503 treg_saturated`. Sizing the pool cannot fix a scan.
                      Index("ix_callrecord_endpoint_id_created_at", "endpoint_id", "created_at"),
                      # The per-user daily call cap (`governance/usage.count_today`, on every
                      # capped call): "this org, this member, since midnight". Without the triple
                      # the planner BitmapAnds the member's WHOLE history through
                      # `ix_callrecord_user_email`. Revision 0023 builds it concurrently.
                      Index("ix_callrecord_org_id_user_email_created_at", "org_id", "user_email", "created_at"),
                      Index("ix_callrecord_org_id_created_at", "org_id", "created_at"),
                      # "This team's newest N" (0054): `/calls` pages by id; local runs are too
                      # sparse for any org-wide index to find quickly, and page by time.
                      Index("ix_callrecord_org_id_id", "org_id", "id"),
                      Index("ix_callrecord_org_local_run", "org_id", "created_at", "id",
                            postgresql_where=text("kind = 'local_run'"),
                            sqlite_where=text("kind = 'local_run'")),
                      Index("ix_callrecord_org_key_id", "org_id", "api_key_id", "id",
                            postgresql_where=text("api_key_id IS NOT NULL"),
                            sqlite_where=text("api_key_id IS NOT NULL")),)

    # What a customer asked: a read of the row leaves it out, and using it unread raises.
    __mapper_args__ = {"properties": {"request_text": deferred(_REQUEST_TEXT, raiseload=True)}}

    # 64-bit. On PostgreSQL the table is partitioned by week on `created_at` and its primary key
    # is (id, created_at); ids come from one sequence, so `id` alone still names one row.
    id: int | None = Field(default=None, primary_key=True, sa_type=_AUDIT_ID)
    # No foreign key (revision 0140): data-model.md, "Call-path tables have no foreign key to `org`".
    org_id: int | None = Field(default=None)
    user_email: str = Field(index=True)
    tool_name: str = Field(index=True)
    method: str
    path: str
    status_code: int
    # Execution path: "call", "async_poll" (owned free status read, hidden from Activity),
    # or "local_run" (/tools/{name}/grant).
    # Server-side CLI runs live in RunRecord ("server_run"). Lets the usage view break down by kind.
    kind: str = Field(default="call")
    # The RUNTIME that made the call — "claude-code", "codex", "cursor", … — self-reported by the
    # treg CLI via X-Treg-Client (attribution, NOT authentication: anything holding the token can
    # claim any name). "" = unreported. What makes the observed-agents roster possible.
    client: str = Field(default="")
    # The key snapshot used for this call. Historical rows before managed-key tracking keep NULL.
    # Logical reference only: Activity must survive key and membership lifecycle changes.
    api_key_id: int | None = Field(default=None)
    api_key_name: str | None = Field(default=None)
    api_key_prefix: str | None = Field(default=None)
    # Catalog call telemetry (NULL on a plain tool call).
    # What a direct catalog call actually did: which endpoint, whose credential paid for it, what we
    # expected it to cost vs what the provider said it cost, and how big/slow the answer was. The
    # money itself is NOT here — it landed synchronously in the ledger (see domain/money); this table is
    # analytics and is allowed to lose rows.
    endpoint_id: str | None = Field(default=None)
    provider: str | None = Field(default=None)
    # tool | credential | platform — which rung of the credential ladder served it. "platform" is the
    # only one that spends treg's own money, so this is what a spend audit groups by.
    credential_tier: str | None = Field(default=None)
    cost_estimated_micro: int | None = Field(default=None)  # what reserve withheld (platform tier only)
    cost_observed_micro: int | None = Field(default=None)   # the provider's own reported charge, when it reports one
    # What actually hit the org's balance: the settle amount, or 0 on a release/402/429. The estimate
    # alone over-reports a released call as spend, so displays must prefer this when present.
    cost_charged_micro: int | None = Field(default=None)
    duration_ms: int | None = Field(default=None)
    response_bytes: int | None = Field(default=None)
    # sha256 of endpoint_id + the canonicalized query + body — an identity for "the same call again".
    # The hash itself never carries a body, so it is safe to keep forever; it is the future cache key
    # and the repeat-rate signal. For the ONE case where a body IS retained, see
    # `error_request` below — it is deliberately narrow and does not weaken this column's guarantee.
    params_hash: str | None = Field(default=None)
    # Failure evidence (NULL unless a relayed call failed).
    # The only place treg retains request or response CONTENT, and the exception to "bodies are not
    # stored". Written on failed catalog, own-key, and plain own-tool calls: production failures
    # without the provider's answer cannot be diagnosed.
    # Never written for a success, and never exposed by the team-facing `/calls` route.
    #
    # Both are REDACTED and TRUNCATED at the point of capture (see application/call/evidence.py
    # `_secret_renderings`): every
    # injected credential is exact-matched out first, then known third-party secret shapes. They are
    # evidence for a human, never an exact replay — `error_request` cannot reconstruct the call.
    # Both are overwritten with '<expired>' once past the retention window, so "captured then aged
    # out" stays distinguishable from "never captured".
    error_request: str | None = Field(default=None)
    error_response: str | None = Field(default=None)
    # Set when TREG refused the call before a byte went upstream; NULL when the provider answered
    # (whatever its status). Values: auth (bad/expired token) | policy (ACL/deny rule/suspension) |
    # balance (402 insufficient prepaid balance) | cap (429 daily caps) | resolution (no such tool
    # or endpoint) | request (malformed pre-relay: wrong method, missing param, bad body) |
    # own_credit (402 an own key held after a streak of out-of-credit answers). What
    # separates "the provider failed" from "we said no" — without it a paywall 402 is
    # indistinguishable from a provider error, and provider stats absorb our own refusals.
    refused_by: str | None = Field(default=None)
    # Caller tags (X-Treg-Meta).
    # A builder reselling treg tags each call with their OWN ids ("customer=cust_8123,
    # workspace=ws_9") so they can attribute, budget and invoice their users. `tags` is the whole
    # bag; `budget_dim`/`budget_val` are the flat copy of the org's PRIMARY dimension, which is
    # what a per-tag report groups by without folding JSON (see TagSpend for the money side).
    # "" — never NULL — because NULLs are distinct in a unique index on both engines.
    # Echoed to the caller as X-Treg-Call-Id and used as the ledger call_id on a metered call, so a
    # builder can join this row, the money rows and their OWN records on one value.
    call_ref: str = Field(default="", index=True)
    budget_dim: str = Field(default="")
    budget_val: str = Field(default="")
    tags: dict | None = Field(default=None, sa_column=Column("tags", JSON, nullable=True))
    created_at: NaiveUTC = Field(default_factory=_now)
    # True when the archive served this answer instead of the vendor (X-Treg-Cache: hit).
    # Declared LAST to match the migration's ALTER TABLE ADD COLUMN append position.
    cached: bool = Field(default=False)
    # Did the provider FIND something? Decided at settle from the response body by the endpoint's
    # routing adapter (`catalog/adapters.yaml` `miss`), never stored as content — only the verdict.
    # An accepted async submission stays NULL until terminal evidence arrives; the task row
    # retains that verdict across an audit insert race.
    # NULL = no adapter could tell (or the call failed). Feeds `stats.observed` `hit_rate`, the
    # P(hit) of the router's expected-cost-per-hit ranking.
    hit: bool | None = Field(default=None)
    # The archive identities of the answer this call received — `ArchiveKey.key_hash` (the
    # question) and `ArchiveSnapshot.content_hash` (the exact bytes) — set only when the archive
    # recorded or served it, i.e. metered platform 2xx calls while recording is on. The join
    # behind the team-facing `/calls/{id}/result`. Not indexed on purpose: the read starts from
    # this row by id and both targets carry their own index. Last columns (alembic appends).
    archive_key_hash: str | None = Field(default=None)
    archive_content_hash: str | None = Field(default=None)
    # The call surface when it is not `/call/`: "table" for `/table/`, whose caller receives a
    # reshaped answer rather than the archived bytes. NULL on `/call/` and on rows before 0128.
    surface: str | None = Field(default=None)
    # The provider's share of `duration_ms` (set by the call path; see `upstream_ms` there): the
    # request until its answer is read. NULL when no request reached the provider, and on rows
    # written before the column existed.
    upstream_ms: int | None = Field(default=None)
    # The contract's verdict word for this answer (`catalog/contracts.yaml` `verdict`): `valid`,
    # `catch_all`, `unknown`... for a verify, `verified`/`unverified` for a find. Set where `hit`
    # is, by the same adapter, and like `hit` copied from the task row for an async submission.
    # NULL = the contract records no verdict, the answer carried none, or the provider used a
    # word its adapter does not map. Never content: one word from a closed list.
    verdict: str | None = Field(default=None)
    # What the row's own declaration judged this answer (`results.judged_outcome`): `hit`,
    # `miss`, `error` or `not_found`. Reliability reads it before the status code, so a 2xx error
    # is no success and the target's own 404 counts against nobody. `failed`:
    # the provider's own failure under a 4xx (its declared failure body, or a 401 or a
    # declared 403 that refused treg's own key), counted against the endpoint.
    # NULL = an async submission, a non-2xx the declaration does not
    # decide, or a row written before the column existed; those keep the status rule.
    outcome: str | None = Field(default=None)
    # A routed parent's link to the answer its caller received: the `call_ref` of the child attempt
    # whose body is the `raw` returned (the winner; an upgrade's own served child; under a merge the
    # winner, not `served_by`). Read the child row by this exact ref (`ix_callrecord_call_ref`); its
    # own archived answer, or for an async provider the terminal answer filed under the ref
    # (`archive.load_terminal_responses`), is the delivered one only when its content hash is
    # `served_content_hash` below. Anything else is archive unavailable.
    # NULL on every other row, on a failure or miss with no provider body, when the router wrote
    # `raw` itself (a declared miss status, a failed async task, a non-JSON body), when it cannot verify
    # that `raw` preserves the JSON value (a rounded number, a repeated key), on an answer over
    # `route.SERVED_CHECK_MAX` (256 KiB), on a pending 202 (the caller got the submission ticket,
    # not the answer later filed under its ref), on an answer an overflow aggregator served
    # (its row and the direct attempt's share one ref), and on rows written before
    # the column (0127). NULL means no usable link was recorded, never that no answer was served.
    # A logical reference only, never a foreign key: either row may be shed.
    served_call_ref: str | None = Field(default=None)
    # sha256 of the exact bytes returned as `raw` (`archive.content_hash`'s digest), set with
    # `served_call_ref`. The ref says where to look; this says whether what is found there is what
    # the caller got. A reader takes an archived answer only when its `content_hash` equals this:
    # another poller's terminal answer, a body the call path changed before delivery (the provider's
    # reported charge removed) or a ticket never match, and count as archive unavailable. The one
    # removal `/calls/{id}/result` repeats before comparing is the row's `provider_cost`.
    served_content_hash: str | None = Field(default=None)
    # The end user the call named (`EndUser.id`, X-Treg-End-User). On an account provider it ran on
    # that end user's connection. A logical reference: the row outlives the end user. Appended last.
    end_user_id: int | None = Field(default=None)
    # On a routed root's row only: whether the call hit, set when its `cost_charged_micro` is
    # evidence of what the job costs (every attempt on treg's key or a keyless provider, none a
    # free archive answer, every charge settled). NULL everywhere else. Folded into
    # `RoutedCostDay`; never read by reliability, which keeps the status rule for routed rows.
    route_cost_hit: bool | None = Field(default=None)
    # The query and body of a call whose record is one object in storage. '' when it had none; NULL on
    # every other row. docs/context/architecture/data-model.md, "The request on a call's row".
    request_text: str | None = Field(default=None, sa_column=_REQUEST_TEXT)


class CallRecordRemoval(SQLModel, table=True):
    """A deletion or erasure of `callrecord` rows, for copies kept outside this database
    (docs/context/architecture/data-model.md, "Removals of call records"). Append-only, written
    only by `domain/governance/call_removals.py` in the transaction of the removal. `org_id` has no
    foreign key: the rows outlive their team."""

    __table_args__ = (Index("ix_callrecordremoval_org_id_call_ref", "org_id", "call_ref"),)

    id: int | None = Field(default=None, sa_column=Column(
        BigInteger().with_variant(Integer(), "sqlite"), primary_key=True))
    created_at: NaiveUTC = Field(default_factory=_now)
    org_id: int
    call_ref: str | None = Field(default=None)   # NULL: the team was deleted, with all its calls
    # The call's `path` was cut to its origin and its `params_hash` cleared, besides its archive
    # pointers. Always false on a deleted team's row.
    trimmed: bool = Field(default=False)


class RunRecord(SQLModel, table=True):
    """Audit for server-side CLI runs (`treg run`): who ran which tool's CLI, with what args, in
    which org, and the result. Written off the request path (fire-and-forget) like CallRecord.
    `argv` never contains a secret value (secrets are injected via env, not the command line).
    """

    __table_args__ = (
        Index("ix_runrecord_org_key_id", "org_id", "api_key_id", "id",
              postgresql_where=text("api_key_id IS NOT NULL"),
              sqlite_where=text("api_key_id IS NOT NULL")),
    )

    id: int | None = Field(default=None, primary_key=True)
    org_id: int | None = Field(default=None, foreign_key="org.id", index=True)
    user_email: str = Field(index=True)
    bundle_name: str = Field(index=True)  # the TOOL name since the tool-side unification (column name is historical)
    argv: list = Field(default_factory=list, sa_column=Column("argv", JSON))
    exit_code: int
    duration_ms: int
    client: str = Field(default="")  # runtime attribution, same contract as CallRecord.client
    api_key_id: int | None = Field(default=None)
    api_key_name: str | None = Field(default=None)
    api_key_prefix: str | None = Field(default=None)
    created_at: NaiveUTC = Field(default_factory=_now)

    # Attribution snapshot: never infer ownership from a current membership or lossy audit.
    tags: dict | None = Field(default=None, sa_column=Column("tags", JSON, nullable=True))


class Bundle(SQLModel, table=True):
    """A skill: the named grouping of a recipe (SKILL.md) + its secrets + its tool(s) — pure
    packaging. "Register a skill" creates a bundle; its secrets/tools point back via `bundle_id`.

    Execution config (both `treg run` tiers) lives on `Tool.cli` — one profile, read by the local
    grant path and the server runner alike. The old bundle-side run
    columns (runtime/package/entrypoint/runnable) were folded into `Tool.cli` by a startup
    migration; they may still exist physically in older databases but nothing reads them.
    """

    id: int | None = Field(default=None, primary_key=True)
    org_id: int | None = Field(default=None, foreign_key="org.id", index=True)
    name: str = Field(index=True)
    owner: str = Field(default="bootstrap", index=True)  # creator email (audit)
    recipe: str = Field(default="")  # the SKILL.md text (the shareable how-to)
    # Companion files so a whole skill folder travels, not just SKILL.md: {relpath: text-content},
    # nested paths allowed (e.g. "reference/fields.md", "scripts/run.py"). Excludes secrets + binaries;
    # `skill install` reconstructs the tree. Text only — a skill folder is assumed small.
    files: dict = Field(default_factory=dict, sa_column=Column("files", JSON))
    created_at: NaiveUTC = Field(default_factory=_now)


class Ephemeral(SQLModel, table=True):
    """Short-lived server state that must survive a restart and stay correct across instances:
    emailed OTPs, auth rate-limit windows, and CLI pairing handshakes. Keyed
    by (ns, k) — a namespace plus the key within it; `v` is an
    opaque JSON payload; rows past `expires_at` are swept lazily (see treg.ratestore). This is the
    DB home for what used to be per-process dicts (backlog #3) — so counters can't be reset by a
    restart and stay correct on more than one instance. CLI pairing uses locked updates and atomic
    consumption in application.auth; its codes and completed credentials are encrypted."""

    ns: str = Field(primary_key=True)
    k: str = Field(primary_key=True)
    v: dict = Field(default_factory=dict, sa_column=Column("v", JSON, nullable=False))
    expires_at: NaiveUTC = Field(index=True)


class PendingOAuth(SQLModel, table=True):
    """An in-flight OAuth connect (Phase C). `state` is the unguessable lookup/CSRF key carried
    through the provider redirect. `client_secret` is encrypted at rest. On callback we exchange
    the code for tokens and create the resulting oauth Secret (in `org_id`), then mark this done.
    """

    id: int | None = Field(default=None, primary_key=True)
    org_id: int | None = Field(default=None, foreign_key="org.id", index=True)
    state: str = Field(index=True, unique=True)
    name: str
    owner: str = Field(index=True)
    client_id: str
    client_secret: str  # encrypted
    auth_uri: str
    token_uri: str
    scopes: str = ""  # space-joined
    redirect_uri: str
    # The registry service this connect came from ("" for a bring-your-own-app connect). Carried
    # through the redirect so the callback knows which provider's tool to auto-provision.
    provider: str = Field(default="")
    # One catalog provider can have more than one explicit OAuth grant. Instagram uses a
    # direct Instagram grant by default and a separate Facebook Page grant for Page-only tools.
    authorization_method: str = Field(default="")
    # Per-provider auth quirks, captured at start so the callback exchanges the code the same way
    # the consent URL was built. `code_verifier` is PKCE (empty = not used); `auth_params` is a JSON
    # object of extra consent-URL query params.
    code_verifier: str = Field(default="")
    auth_params: str = Field(default="")
    token_endpoint_auth_method: str = Field(default="client_secret_post")
    # TikTok spells the client identifier `client_key` and comma-joins scopes. Snapshotted here for
    # the same reason as the fields above: the callback must speak the dialect the consent URL used.
    client_id_param: str = Field(default="client_id")
    scope_separator: str = Field(default=" ")
    # Meta only: swap the short-lived code-exchange token for a ~60-day one before storing it.
    # Snapshotted for the same reason as the fields above — the callback must not have to look the
    # provider up again to know how the token was meant to be obtained.
    long_lived_exchange: bool = Field(default=False)
    # Empty keeps the legacy boolean behavior. "instagram" uses Instagram's ig_exchange_token
    # endpoint and records its renewable long-lived-token protocol in the encrypted blob.
    long_lived_exchange_style: str = Field(default="")
    # Which existing connection this consent is REPLACING, if any. Set when the user reconnects or
    # widens access on a specific account; left null when they are adding another one. Without it
    # the callback cannot tell "renew this Slack workspace" from "attach a second Slack workspace",
    # and has to guess.
    replaces_secret_id: int | None = Field(default=None)
    # Set when this consent is for one of the team's end users, not for the team itself.
    end_user_id: int | None = Field(default=None)
    # Where the callback sends the end user afterwards; empty keeps the "you can close this tab" page.
    return_url: str = Field(default="")
    status: str = Field(default="pending")  # pending | done | error
    secret_id: int | None = Field(default=None)
    detail: str = Field(default="")
    created_at: NaiveUTC = Field(default_factory=_now)


class Secret(SQLModel, table=True):
    """A stored credential blob. `value` is sealed by `infra/credential_cipher.py` (KMS or Fernet).

    `kind` selects the injector used at call time (env | secret_file | cli_auth | oauth).
    """

    id: int | None = Field(default=None, primary_key=True)
    org_id: int | None = Field(default=None, foreign_key="org.id", index=True)
    name: str = Field(index=True)
    owner: str = Field(default="bootstrap", index=True)  # creator email (audit)
    kind: str = Field(default="env")
    value: str  # encrypted at rest; never returned to clients
    bundle_id: int | None = Field(default=None, foreign_key="bundle.id", index=True)
    # Freshness/validity - set by the health runner. status: unknown | ok | invalid.
    health_status: str = Field(default="unknown")
    health_detail: str = Field(default="")
    health_checked_at: NaiveUTC | None = Field(default=None)

    # Connection metadata (registry connects — see oauth_providers.py). Empty `provider` means this
    # credential did not come from the registry (uploaded, or a bring-your-own-app connect).
    provider: str = Field(default="", index=True)
    # The explicit grant that minted this credential. Kept separate from provider so two grants for
    # one logical provider never overwrite or impersonate each other.
    authorization_method: str = Field(default="", index=True)
    granted_scopes: str = Field(default="")  # space-joined; what the user ACTUALLY consented to
    resource_ref: str = Field(default="")  # the chosen site / property / account this connection acts on
    # The human name for that ref. Upstream ids are opaque ("properties/384078430"); showing one to
    # a user tells them nothing about which site they picked, so the label is stored alongside it.
    resource_name: str = Field(default="")

    # Expiry is a SEPARATE axis from health_status. health answers "does this credential work";
    # expiry answers "how long will it keep working". A non-refreshable token (LinkedIn issues no
    # refresh_token at the non-partner tier) is perfectly healthy right up until it silently dies,
    # so it has to be surfaced on its own or the user gets no warning at all.
    expires_at: NaiveUTC | None = Field(default=None)
    last_refresh_at: NaiveUTC | None = Field(default=None)
    last_error: str = Field(default="")
    # Whether an oauth credential can be renewed unattended, recorded with each write so listing
    # connections never opens one. Null on rows written before it existed.
    refreshable: bool | None = Field(default=None)
    # The team's end user this connection belongs to (`EndUser.id`); null for a team connection.
    # An end-user connection is never picked for a call that does not name that end user.
    end_user_id: int | None = Field(default=None, index=True)

    created_at: NaiveUTC = Field(default_factory=_now)


class EndUser(SQLModel, table=True):
    """One of a team's own customers, who connects accounts through the team's connect links and
    never signs in to treg. `external_id` is the team's own id for them, opaque to treg."""

    __table_args__ = (UniqueConstraint("org_id", "external_id", name="uq_enduser_org_external_id"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(index=True)
    external_id: str
    # The team's own readable name for them ("Acme Corp"), sent with a connect link; optional.
    label: str | None = Field(default=None)
    # Who made the first connect link for them: the member's or agent key's email.
    created_by: str = Field(default="")
    created_at: NaiveUTC = Field(default_factory=_now)
    # Their own limits. NULL = the team's (`Org.end_user_*`), -1 = no limit.
    daily_cap_micro: int | None = Field(default=None, sa_type=BigInteger)
    calls_per_day: int | None = Field(default=None)
    # Counted only while a call limit applies to them.
    calls_today: int = Field(default=0, sa_column=Column("calls_today", Integer, nullable=False, server_default="0"))
    calls_today_day: date | None = Field(default=None)


class EndUserJob(SQLModel, table=True):
    """A job, task or result id that an answer gave to one end user. Only that end user may read it."""

    __table_args__ = (UniqueConstraint(
        "org_id", "end_user_id", "provider", "kind", "resource_id", name="uq_enduserjob_owner"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int
    end_user_id: int = Field(index=True)
    provider: str
    kind: str
    resource_id: str
    created_at: NaiveUTC = Field(default_factory=_now)


class AdClickStash(SQLModel, table=True):
    """First-party click observed alongside an email, usable for 90 days."""

    email: str = Field(primary_key=True)
    # Percent-encoded kind + capped 255-character id + 64-character landing (12 bytes per Unicode char).
    raw_cookie: str = Field(max_length=4096)
    created_at: NaiveUTC = Field(default_factory=_now)
    updated_at: NaiveUTC = Field(default_factory=_now)


class AdConversion(SQLModel, table=True):
    """One conversion owed to Google Ads — an OUTBOX row, not a log line.

    Written synchronously inside the transaction of the event it describes, so the event and its
    pending conversion commit or fail together — true for `signup` (queued alongside the grant;
    `_grant_signup_promo`'s single commit lands both) and `first_call` (queued and committed on its
    own dedicated session). It is NOT true for `paid`: `_credit` commits the credit immediately after
    `ledger.topup()` stages it, before queueing the conversion, so a crash between the two commits
    loses that conversion permanently. This
    gap is a known, accepted trade-off (2026-08-17) rather than a reason to restructure `domain/money` —
    see `docs/context/architecture/ads-conversions.md`. A background worker uploads every row later;
    until then `uploaded_at` is NULL. The unique constraint on (org_id, action) is what makes every
    fire site idempotent — a webhook redelivery or a retried signup bounces off it instead of
    double-counting.
    """

    __table_args__ = (UniqueConstraint("org_id", "action", name="uq_adconversion_org_action"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(index=True, foreign_key="org.id")
    action: str  # adsconv.ACTION_* — "signup" | "first_call" | "paid"
    dedupe_key: str = Field(default="")  # provenance (e.g. the Stripe PaymentIntent id); not the key
    value_usd_micro: int = Field(default=0)  # converted to AUD at upload time, never stored as AUD
    # Naive UTC (no tzinfo): columns are TIMESTAMP WITHOUT TIME ZONE, and Postgres rejects tz-aware
    # values into naive columns. Use _now (defined above) to stay consistent with other tables.
    created_at: NaiveUTC = Field(default_factory=_now)
    uploaded_at: NaiveUTC | None = Field(default=None, index=True)
    # Retryable failures wait here with exponential backoff. Terminal per-row failures keep the
    # outbox row and error for inspection rather than being mislabeled as uploaded or disappearing.
    next_attempt_at: NaiveUTC | None = Field(default=None, index=True)
    failed_at: NaiveUTC | None = Field(default=None, index=True)
    attempts: int = Field(default=0)
    error: str = Field(default="")


class AffiliateLead(SQLModel, table=True):
    """A team that arrived through an affiliate's Dub link: the lead Dub is owed (an outbox row).

    Written in the team-creation transaction, uploaded later by `application.affiliates`. One per
    team: the unique org id makes every redelivery and retry idempotent. The row is also the
    durable record that the team is attributed. Billing tags the team's Stripe customer only once
    the lead is `verified_at`: Dub accepted it and its partner is not the team's own owner.

    Exactly one source: a link click (`click_id`, from the `?dub_id=` cookie) or a partner code
    typed at a CLI or agent signup (`partner_code`, with the `country` Dub requires for that lead).
    """

    __table_args__ = (
        UniqueConstraint("org_id", name="uq_affiliatelead_org"),
        CheckConstraint("(click_id IS NULL) <> (partner_code IS NULL)", name="ck_affiliatelead_one_source"),
    )

    id: int | None = Field(default=None, primary_key=True)
    org_id: int
    user_id: int = Field(index=True)
    click_id: str | None = None
    partner_code: str | None = None
    country: str = Field(default="")
    partner_id: str | None = None
    created_at: NaiveUTC = Field(default_factory=_now)
    uploaded_at: NaiveUTC | None = Field(default=None, index=True)
    verified_at: NaiveUTC | None = Field(default=None, index=True)
    stripe_synced_at: NaiveUTC | None = Field(default=None, index=True)
    next_attempt_at: NaiveUTC | None = Field(default=None, index=True)
    failed_at: NaiveUTC | None = Field(default=None, index=True)
    attempts: int = Field(default=0)
    error: str = Field(default="")


class AffiliateBonus(SQLModel, table=True):
    """One paid top-up of a team a partner brought, and the bonus credit its offer earned: the
    partner offer's outbox row (`application.affiliate_bonus`).

    Written with the top-up's credit, decided later by the affiliate worker, which reads the offer
    from Dub with no connection held. The unique `payment_intent` makes each payment decided once;
    `outcome` records why it paid what it paid (`granted`, `no_offer`, `below_minimum`, ...), so
    "why did I not get the bonus" has an answer. `block_id` names the granted credit block.
    """

    __table_args__ = (UniqueConstraint("payment_intent", name="uq_affiliatebonus_payment"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(index=True)
    payment_intent: str
    topup_micro: int = Field(sa_type=BigInteger)
    fingerprint: str | None = None
    created_at: NaiveUTC = Field(default_factory=_now)
    next_attempt_at: NaiveUTC | None = Field(default=None, index=True)
    attempts: int = Field(default=0)
    decided_at: NaiveUTC | None = Field(default=None, index=True)
    outcome: str = Field(default="")
    offer: str = Field(default="")
    bonus_micro: int = Field(default=0, sa_type=BigInteger)
    block_id: str | None = None
    error: str = Field(default="")


class AffiliateCardClaim(SQLModel, table=True):
    """A card (Stripe's opaque per-card `fingerprint`) that already earned a fixed partner offer. Like
    `AffiliateClaim` it has no `org_id` and outlives the team: deleting a team that spent its bonus
    never lets the same card earn it again. Unique, so a card earns it once."""

    __table_args__ = (UniqueConstraint("fingerprint", name="uq_affiliatecardclaim_fingerprint"),)

    id: int | None = Field(default=None, primary_key=True)
    fingerprint: str
    created_at: NaiveUTC = Field(default_factory=_now)


class AffiliateClaim(SQLModel, table=True):
    """A person a partner already brought, by inbox (`promotions.promo_inbox`): a partner earns on
    the person, once. Staged with the team's `AffiliateLead`; it has no `org_id` and outlives the
    team and the user, so deleting a team never makes its creator attributable again. Not unique:
    two teams racing for one inbox leave two rows, never a failed signup."""

    id: int | None = Field(default=None, primary_key=True)
    inbox: str = Field(index=True)
    user_id: int
    created_at: NaiveUTC = Field(default_factory=_now)


class Tool(SQLModel, table=True):
    """A registered capability: a name + an upstream base + a LIST of credential bindings.

    The proxy *relays* — it never models the upstream. Each binding in `bindings` is one
    injection applied to every call: {secret_id, injector, location, name, format, secret_field}.
    A request may carry several (e.g. google-ads: OAuth bearer + developer-token header). A
    binding's secret may be one another member uploaded (use-without-hold). `name` is unique
    per org (two orgs may register the same tool name).
    """

    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_tool_org_name"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int | None = Field(default=None, foreign_key="org.id", index=True)
    name: str = Field(index=True)
    owner: str = Field(default="bootstrap", index=True)  # creator email (audit)
    base_url: str  # e.g. https://us.posthog.com
    host: str = Field(default="", index=True)  # netloc of base_url — indexed for URL-passthrough resolution
    bindings: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    # Optional usage examples surfaced in the dashboard: [{method, path, note}]. Per-tool, since
    # every upstream differs. Filled from a skill's treg.json `examples` (or set via tool add/update).
    examples: list[dict] = Field(default_factory=list, sa_column=Column("examples", JSON))
    # Optional health probe: {method, path, expect_status} — the runner calls it to validate creds.
    health_check: dict | None = Field(default=None, sa_column=Column("health_check", JSON))
    # Optional local-run profile (`treg run`): {enabled, bin, inject[], deny[], deny_defaults,
    # noninteractive}. Creator-declared via treg.json `cli` (enabled=true) or catalog-attached
    # (disabled until the owner opts in).
    cli: dict | None = Field(default=None, sa_column=Column("cli", JSON))
    bundle_id: int | None = Field(default=None, foreign_key="bundle.id", index=True)
    # Optional sub-scope inside the org. NULL = ORG-WIDE. A project is a LABEL + ACL scope, never a
    # namespace: `name` stays unique per (org_id, name). See Project.
    project_id: int | None = Field(default=None, foreign_key="project.id", index=True)
    created_at: NaiveUTC = Field(default_factory=_now)


class CapabilityPin(SQLModel, table=True):
    """"For THIS job, our team uses THIS provider." One row per (org, capability).

    Not expressible as a DenyRule. A deny is negative and closed — blocking the other eight providers
    of a capability leaves the ninth allowed by accident the day a tenth is added to the catalog. A
    pin is positive and stays correct as the catalog grows.

    It is a real gate, not a hint: a catalog call to a DIFFERENT provider of a pinned capability is
    refused, naming the endpoint the team does use. A hint would be honoured by a well-behaved agent
    and ignored by the one you actually needed to stop — and the point of team policy is that it does
    not depend on the caller's goodwill.

    Deliberately per-capability, not per-provider: "we use Hunter for finding work emails" is a
    decision a team can hold in its head, whereas "we use Hunter" says nothing about the twelve other
    jobs Hunter also happens to serve.

    **Boundary — a pin governs the CATALOG, not every route to a vendor.** It is enforced where an
    endpoint is addressed by its catalog id, which is the only way to reach treg's own key, so it
    cannot be side-stepped to spend OUR money. A team that holds its own key for another provider can
    still call that provider by upstream URL: that is their credential and their bill, and blocking
    it is what `DenyRule` (host-scoped, applied to every shape of call) is for. Two tools, two jobs.
    """

    # UNIQUE(org_id, capability): `set_capability_pin` is a SELECT then an INSERT, so two admins
    # pinning the same job at once — or one admin against two web workers — would write two rows.
    # Enforcement would then read them with scalar_one_or_none() and raise MultipleResultsFound,
    # turning a policy row into a 500 on EVERY call to that capability. The database has to be the
    # one that says no.
    __table_args__ = (UniqueConstraint("org_id", "capability", name="uq_pin_org_capability"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    capability: str = Field(index=True)         # e.g. "people.email.find"
    provider: str                               # a catalog provider service id, e.g. "hunter"
    created_by: str = Field(default="")         # the admin who set it — pins outlive their author
    created_at: NaiveUTC = Field(default_factory=_now)


class TeamConfigVersion(SQLModel, table=True):
    """Moves in the commit that changes a team's tools, credentials' metadata, capability pins or deny
    rules, so a process that remembers them knows when to read them again. Row 0 is every team's.
    `infra/team_config_version.py` is its only writer. A deleted team's row stays: a version that
    started again could equal one a process still remembers."""

    org_id: int = Field(primary_key=True, sa_column_kwargs={"autoincrement": False})
    version: int = Field(sa_type=BigInteger)


class DenyRule(SQLModel, table=True):
    """A policy rule evaluated on every proxied call: block this host / path / method.

    treg now denies at three layers, deliberately kept apart because each sees something different:
      - `egress.py`   — the OS firewall around an isolated LOCAL run (which hosts that uid may reach),
      - `localrun.check_deny` — the ARGV of a local CLI run (`--live`, `auth token`, …),
      - **this**      — the HTTP request the PROXY is about to relay (host + path + method).

    Scope: `user_id` NULL = the whole org; set = only that member (so one agent can be held tighter
    than the rest of the team). An empty `host`/`path_prefix`/`method` means "any" — so a rule with
    only `method="DELETE"` blocks every delete in the org.

    `verdict` is `deny` today. It exists so approval-required actions ("hold the call, ask a human")
    can land in this same table later without a migration — mirroring the `verdict` vocabulary
    `localrun.py` already uses for its argv errors.
    """

    id: int | None = Field(default=None, primary_key=True)
    org_id: int | None = Field(default=None, foreign_key="org.id", index=True)
    # NULL = applies to everyone in the org. Set = only this member/agent (identified the same way
    # every other member endpoint does, by user id — org_id + user_id IS the membership).
    user_id: int | None = Field(default=None, foreign_key="user.id", index=True)
    # NULL = applies to any tool. Set = only calls made THROUGH a tool in this project — the third
    # optional scope axis, composed with user_id as AND (both NULL-means-any, like project_access).
    # A URL-passthrough call resolves to a tool first, so it carries a project too.
    project_id: int | None = Field(default=None, foreign_key="project.id", index=True)
    host: str = Field(default="")  # netloc, case-insensitive; "" = any host
    path_prefix: str = Field(default="")  # "" = any path
    method: str = Field(default="")  # "" = any method
    verdict: str = Field(default="deny")  # deny | approve (approve = reserved, see docstring)
    note: str = Field(default="")  # why this exists — shown in the refusal so it names its source
    created_by: str = Field(default="")  # admin email (audit)
    created_at: NaiveUTC = Field(default_factory=_now)


class CreditBlock(SQLModel, table=True):
    """One funding event's worth of credit — a promo grant or a purchase — and what's left of it.

    Blocks rather than a single scalar balance because the FUNDING SOURCE has to survive: purchased
    credit is a deferred-revenue liability and refundable, promotional credit is a marketing expense
    and never refundable. Spend therefore burns promotional-first, then oldest-purchased-first
    (ledger.settle), which also keeps the refundable pool as small as possible.

    `remaining_micro` is decremented only by settles. `expires_at` is unused today (promo credit has
    no expiry yet) — it exists so adding one is a policy change, not a migration.
    """

    id: str = Field(primary_key=True)  # 32 hex characters (ids.new_id)
    org_id: int = Field(foreign_key="org.id", index=True)
    kind: str = Field(default="promotional", index=True)  # promotional | purchased | campaign | …
    amount_micro: int = Field(sa_type=BigInteger)  # granted amount, micro-USD (1e-6 USD) — never mutated
    remaining_micro: int = Field(sa_type=BigInteger)  # what's left to spend from this block
    currency: str = Field(default="USD")
    expires_at: NaiveUTC | None = Field(default=None)
    # The already-authorized payment this block was funded by. Doubles as the idempotency
    # key for money.topup - a redelivered webhook must not credit twice. **UNIQUE**, because the
    # check in `topup` is a SELECT then an INSERT: two concurrent deliveries of the same PaymentIntent
    # both find nothing and both credit. Stripe delivers at least once, retries after the 500 the
    # handler deliberately returns, and prod can run more than one instance — so the database has to
    # be the one that says no. NULL is exempt from a unique index, so promo blocks are unaffected.
    stripe_payment_intent: str | None = Field(
        default=None, index=True, sa_column_kwargs={"unique": True})
    created_at: NaiveUTC = Field(default_factory=_now)
    campaign_id: int | None = Field(default=None)


class PromoCampaign(SQLModel, table=True):
    """A promo link (`/?promo=<code>`): the first team of a new verified user who came through it gets
    `amount_micro` in place of the signup gift, while spots last (docs/context/architecture/money.md
    "Promo campaigns").

    `claimed` counts spots taken. It only grows, through one conditional UPDATE that also checks
    `cap`, `active` and `ends_at`, so two signups can never both take the last spot. `video_allowed`
    is read when credit is spent, not when it is granted: switching it off also stops credit
    already granted from paying for purchased-only platforms. `tiers`, when set, prices spots by their
    number: `[{"spots": 500, "amount_micro": ...}, ...]` covers the first spots in order, and
    `amount_micro` pays every spot after them. Written only by `domain.identity.promotions`.
    """

    id: int | None = Field(default=None, primary_key=True)
    code: str = Field(sa_column_kwargs={"unique": True})
    amount_micro: int = Field(sa_type=BigInteger)
    tiers: list | None = Field(default=None, sa_column=Column("tiers", JSON, nullable=True))
    cap: int
    claimed: int = Field(default=0)
    ends_at: NaiveUTC | None = Field(default=None)
    video_allowed: bool = Field(default=False)
    active: bool = Field(default=True)
    note: str = Field(default="")
    created_at: NaiveUTC = Field(default_factory=_now)
    updated_at: NaiveUTC = Field(default_factory=_now)


class AgentPayer(SQLModel, table=True):
    """The payer team of one wallet address on one network that pays per call with no treg
    account (docs/context/architecture/agent-payments.md). Its membership has no token: only a
    verified payment or proof from `address` on `network` acts for it. Credit on one network never
    pays on another: one address can have a different owner per chain (a smart wallet). Staged only
    by `governance.teams.make_payer_team`."""

    network: str = Field(primary_key=True)  # e.g. tempo:4217, eip155:8453
    address: str = Field(primary_key=True)  # lowercase 0x hex, 20 bytes
    org_id: int = Field(unique=True)
    created_at: NaiveUTC = Field(default_factory=_now)


class AgentPayment(SQLModel, table=True):
    """One payment proof presented by an agent payer, used at most once (`proof_id` UNIQUE).
    `credit` = proved key control and drew existing credit, never settled; `settling` = chain
    settlement started; `settled` = confirmed and topped up under `agentpay:<proof_id>`;
    `failed` = settlement refused or expired unsettled; `expired` = a `credit` proof that expired
    and was never settled. `treg-worker agentpay reconcile` resolves a `settling` row from the
    chain, or by settling `retry_credential` again, and looks each expired `credit` row up once.
    Written only by `application/agent_payments.py`."""

    id: int | None = Field(default=None, primary_key=True)
    proof_id: str = Field(sa_column_kwargs={"unique": True}, index=True)
    protocol: str          # mpp | x402
    network: str           # e.g. tempo:42431, eip155:84532
    payer_address: str = Field(index=True)
    org_id: int = Field(index=True)
    amount_micro: int = Field(sa_column=Column("amount_micro", BigInteger, nullable=False))
    # treg's fee kept from `amount_micro`; the payer team is credited the rest.
    fee_micro: int = Field(default=0, sa_column=Column("fee_micro", BigInteger, nullable=False))
    status: str = Field(index=True)
    asset: str             # the token contract the transfer moves
    pay_to: str            # the address the transfer credits
    expires_at: NaiveUTC   # after this the authorization can no longer be settled
    reference: str | None = Field(default=None)  # the settlement transaction
    stripe_payment_intent: str | None = Field(default=None)  # settlement `stripe`: the record
    error: str | None = Field(default=None)
    # While `settling`: the signed payment, for a rail that resolves a lost answer by settling again.
    retry_credential: str | None = Field(default=None, sa_type=Text)
    created_at: NaiveUTC = Field(default_factory=_now)
    updated_at: NaiveUTC = Field(default_factory=_now)


class LedgerEntry(SQLModel, table=True):
    """APPEND-ONLY money journal: every balance/block movement writes exactly one row, in the same
    transaction as the movement itself. Nothing edits or deletes a row — a correction is a new
    compensating entry. This is the audit trail we reconcile against the provider's own bill, so it
    is written SYNCHRONOUSLY in-request and never through `audit.py` (which drops rows past its
    queue bound and swallows exceptions — right for analytics, fatal for money).

    `amount_micro` is SIGNED from the org's point of view: a grant/topup/release is positive, a
    reserve/settle is negative. `call_id` correlates the reserve→settle / reserve→release pair.
    """

    # `(org_id, created_at)` serves "this org, since midnight" (`money.spent_today_from_ledger`)
    # and `entries_of` (`/billing`). With only single-column indexes the planner walks the whole
    # platform's day and filters the org in memory. Revision 0021 builds it concurrently.
    # The partial settle index carries `amount_micro` so `money.spend_since` sums a window from the
    # index alone instead of fetching every row's heap page (revision 0089). The partial topup index
    # finds a team's few top-ups without walking all of its rows (revision 0090).
    __table_args__ = (Index("ix_ledgerentry_org_id_created_at", "org_id", "created_at"),
                      Index("ix_ledgerentry_settle_org_id_created_at", "org_id", "created_at",
                            postgresql_include=["amount_micro"],
                            postgresql_where=text("kind = 'settle'"),
                            sqlite_where=text("kind = 'settle'")),
                      Index("ix_ledgerentry_topup_org_id_created_at", "org_id", "created_at",
                            postgresql_where=text("kind = 'topup'"),
                            sqlite_where=text("kind = 'topup'")),
                      Index("ix_ledgerentry_grant_org_id_created_at", "org_id", "created_at",
                            postgresql_where=text("kind = 'grant'"),
                            sqlite_where=text("kind = 'grant'")))

    id: str = Field(primary_key=True)  # 32 hex characters (ids.new_id)
    org_id: int
    block_id: str | None = Field(default=None, index=True)
    # grant | topup | reserve | settle | release | revoke
    kind: str = Field(index=True)
    amount_micro: int  # signed (see docstring)
    call_id: str | None = Field(default=None, index=True)
    endpoint_id: str | None = Field(default=None)
    # Free-form provenance: estimated vs observed cost, the margin applied, payment ref, shortfalls.
    meta: dict = Field(default_factory=dict, sa_column=Column("meta", JSON))
    created_at: NaiveUTC = Field(default_factory=_now, index=True)


class Hold(SQLModel, table=True):
    """An OPEN reservation: money taken out of `Org.balance_micro` for a call that hasn't finished.

    `id` IS the call_id, so the settle/release that closes it needs no second lookup. Rows are
    deleted on settle/release, which makes the table a live list of in-flight spend — and lets the
    reaper (ledger.reap_stale_holds) find the ones a crash between relay and settle stranded. A hold
    referenced by a pending AsyncTaskRecord is deliberately excluded until its worker resolves it.
    """

    id: str = Field(primary_key=True)  # == call_id
    org_id: int = Field(index=True)
    endpoint_id: str = Field(default="")
    amount_micro: int = Field(sa_type=BigInteger)  # what was withheld from the balance (margin already applied)
    created_at: NaiveUTC = Field(default_factory=_now, index=True)
    # Reserved for an endpoint free credit may not pay for: settle draws only `purchased` blocks.
    purchased_only: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    # A team's standing allowance rather than one call's reservation, and the instant until
    # which calls may be admitted against it (set by each refill).
    allowance: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false")),
    )
    heartbeat_at: NaiveUTC | None = Field(default=None)


class CallCharge(SQLModel, table=True):
    """What one call cost, recorded before the charge is applied to the team's credit blocks.

    A short-lived queue, not history: the transaction that applies a row deletes it, and the
    permanent record of the call stays its `settle` ledger entry. `call_id` is the primary key, so
    a call can be recorded once. Owned by `domain/money`.
    """

    __table_args__ = (Index("ix_callcharge_org_id_created_at", "org_id", "created_at"),)

    call_id: str = Field(primary_key=True)
    org_id: int
    endpoint_id: str = Field(default="")
    amount_micro: int = Field(sa_type=BigInteger)  # what the team owes for the call, margin applied
    # The part of `amount_micro` the call never set aside: owed to the balance, not to the
    # allowance hold, which still stands behind other calls.
    overrun_micro: int = Field(
        default=0, sa_column=Column(BigInteger, nullable=False, server_default=text("0")))
    # `created_at` of the allowance hold the call set its money aside from. Only that hold pays
    # for what the call set aside: one opened since stands behind other calls.
    hold_created_at: NaiveUTC | None = Field(default=None)
    meta: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    created_at: NaiveUTC = Field(default_factory=_now)


class AsyncTaskRecord(SQLModel, table=True):
    """A metered async submission whose existing ledger hold awaits terminal evidence."""

    call_id: str = Field(primary_key=True)  # Hold.id and the public X-Treg-Call-Id
    org_id: int = Field(foreign_key="org.id", index=True)
    provider: str = Field(index=True)
    endpoint_id: str = Field(index=True)
    task_id: str | None = Field(default=None, index=True)
    # A fetch-mode descriptor may expose a different provider id after success (MiniMax file_id).
    # It is learned only from an org-authorized terminal poll or the settlement worker.
    result_id: str | None = Field(default=None, index=True)
    poll_url: str | None = Field(default=None)
    reserved_micro: int
    descriptor: dict = Field(default_factory=dict, sa_column=Column("descriptor", JSON, nullable=False))
    # Freezes the whole price rule with the request it was applied to, so a settlement replays
    # from this row alone, whatever the catalog says by the time the task finishes.
    settlement_basis: dict = Field(
        default_factory=dict, sa_column=Column("settlement_basis", JSON, nullable=False))
    created_at: NaiveUTC = Field(default_factory=_now, index=True)
    next_check_at: NaiveUTC = Field(index=True)
    attempts: int = Field(default=0)
    consecutive_failures: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    status: str = Field(default="pending", index=True)
    error: str = Field(default="")
    settled_micro: int | None = Field(default=None)
    # Final contact verdict. Durable here so a fast poll can finish before the best-effort
    # CallRecord writer inserts the submission row.
    hit: bool | None = Field(default=None)
    completed_at: NaiveUTC | None = Field(default=None, index=True)

    # Attribution snapshot: never infer ownership from a current membership or lossy audit.
    tags: dict | None = Field(default=None, sa_column=Column("tags", JSON, nullable=True))
    # The terminal answer's verdict word, kept with `hit` for the same insert race.
    verdict: str | None = Field(default=None)
    key_slot: str | None = Field(default=None)  # config.PlatformSlot label; NULL = primary


class AsyncResourceRecord(SQLModel, table=True):
    """An opaque object created on a shared provider account and owned by one org."""

    __table_args__ = (
        UniqueConstraint(
            "org_id", "provider", "resource_kind", "resource_id",
            name="uq_asyncresource_org_provider_kind_id",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    provider: str = Field(index=True)
    resource_kind: str = Field(index=True)
    resource_id: str = Field(index=True)
    source_call_id: str = Field(index=True)
    created_at: NaiveUTC = Field(default_factory=_now, index=True)

    # Attribution snapshot: never infer ownership from a current membership or lossy audit.
    tags: dict | None = Field(default=None, sa_column=Column("tags", JSON, nullable=True))
    key_slot: str | None = Field(default=None)  # config.PlatformSlot label; NULL = primary


class CallTask(SQLModel, table=True):
    """The provider task an async call's answer names, on every credential tier, read when treg
    relayed that answer. `/tasks/{call_id}` follows it for the team that made the call."""

    call_id: str = Field(primary_key=True)  # the X-Treg-Call-Id the caller holds
    org_id: int = Field(index=True)
    endpoint_id: str
    descriptor: dict = Field(default_factory=dict, sa_column=Column("descriptor", JSON, nullable=False))
    task_id: str | None = Field(default=None)  # NULL: the answer named no task
    poll_url: str | None = Field(default=None)
    # Of the bytes relayed; NULL for a routed pending answer, whose body is treg's own envelope.
    submission_sha256: str | None = Field(default=None)
    tags: dict | None = Field(default=None, sa_column=Column("tags", JSON, nullable=True))
    created_at: NaiveUTC = Field(default_factory=_now, index=True)


class ProviderResource(SQLModel, table=True):
    """A durable object created with treg's shared provider credential for one organization.

    Unlike ``AsyncResourceRecord`` (short-lived poll/fetch ids), these rows are user-visible
    resources with a lifecycle: voices today, and later phone numbers or mailboxes.  BYOK objects
    never enter this table because the provider account already supplies their tenancy boundary.
    """

    __table_args__ = (
        UniqueConstraint(
            "provider", "resource_kind", "upstream_id",
            name="uq_providerresource_provider_kind_upstream",
        ),
        Index(
            "ix_providerresource_org_provider_kind_status",
            "org_id", "provider", "resource_kind", "status",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    provider: str = Field(index=True)
    resource_kind: str = Field(index=True)
    upstream_id: str = Field(index=True)
    display_name: str = Field(default="")
    created_by: str = Field(default="")
    source_call_id: str = Field(default="", index=True)
    status: str = Field(default="active", index=True)  # active | deleted
    created_at: datetime = Field(default_factory=_now, index=True)
    updated_at: datetime = Field(default_factory=_now)
    deleted_at: datetime | None = Field(default=None, index=True)
    key_slot: str | None = Field(default=None)  # config.PlatformSlot label; NULL = primary
    # When the provider ends it by itself (a sandbox's lifetime); NULL for one that lasts until deleted.
    expires_at: datetime | None = Field(default=None)
    # What the provider's answers said of it, for a kind `application/call/resource_facts.py` reads.
    details: dict | None = Field(default=None, sa_column=Column("details", JSON, nullable=True))


class TeamAccount(SQLModel, table=True):
    """treg's sub-account at a provider for one team (docs/context/architecture/team-accounts.md).

    treg opens it under its own main account and pays for it; the team pays treg per call and never
    sees `sealed_key`. Written only by `domain/team_accounts.py`. No foreign key (AGENTS.md), and not
    in `ORG_SCOPED_MODELS`: a deleted team's row stays until the provider has closed the account.
    """

    __table_args__ = (
        # One account per team and provider at a time; a closed one may be followed by a new one.
        Index("uq_teamaccount_org_provider_open", "org_id", "provider", unique=True,
              postgresql_where=text("status <> 'closed'"), sqlite_where=text("status <> 'closed'")),
        UniqueConstraint("provider", "external_id", name="uq_teamaccount_provider_external_id"),
    )

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(index=True)
    provider: str
    external_id: str  # the id treg gave the provider; a closed one is never reused
    account_ref: str = Field(default="")  # the provider's own id for the sub-account
    sealed_key: str = Field(default="")  # credential_cipher, under the team's org; blank once closed
    status: str = Field(default="opening")  # opening | active | closing | closed
    # Who is opening or closing it now: one process at a time talks to the provider about it, and
    # only the holder may record the result. Taken over once `updated_at` is older than the lease.
    lease: str = Field(default="")
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)
    closed_at: datetime | None = Field(default=None)
    # When the first attempt to close it began; kept across retries, so a close that keeps failing
    # can be told from one that just started.
    close_started_at: datetime | None = Field(default=None)


class TeamAccountEvent(SQLModel, table=True):
    """One event a provider posted about a team account (docs/context/architecture/team-accounts.md),
    kept so a repeated delivery is applied once. Written only by `domain/team_accounts.py`.
    `org_id` is empty when no team account has the event's sub-account id."""

    __table_args__ = (UniqueConstraint("provider", "event_id", name="uq_teamaccountevent_provider_event"),)

    id: int | None = Field(default=None, primary_key=True)
    provider: str
    event_id: str
    event_type: str
    org_id: int | None = Field(default=None)
    account_ref: str = Field(default="")
    number_id: str = Field(default="")
    received_at: datetime = Field(default_factory=_now, index=True)
    # A delivery about to email the team claims it here; taken over once older than the claim's
    # life, so a process that died mid-send never blocks the provider's next delivery.
    email_claimed_at: datetime | None = Field(default=None)
    emailed_at: datetime | None = Field(default=None)


class MemberSpend(SQLModel, table=True):
    """What one metered call cost, attributed to the member who made it. Written by `domain/money`
    only, in the transaction that moves the money, and only for a member whose daily spend limit
    applies: the limit is checked against these rows, so an unlimited member writes none.

    Follows its hold like `TagSpend`: the estimate while in flight, the consumed figure (restamped
    to settle time) once settled, deleted on release.
    """

    __table_args__ = (Index("ix_memberspend_membership_created", "membership_id", "created_at"),
                      Index("ix_memberspend_org_created", "org_id", "created_at"))

    id: int | None = Field(default=None, primary_key=True)
    # No foreign keys (AGENTS.md): team deletion clears these rows (ORG_SCOPED_MODELS), and removing
    # a member leaves today's rows for the ledger to reconcile against.
    org_id: int
    membership_id: int
    hold_id: str = Field(index=True)
    settled: bool = Field(default=False)
    amount_micro: int = Field(default=0, sa_type=BigInteger)
    created_at: NaiveUTC = Field(default_factory=_now)


class TagSpend(SQLModel, table=True):
    """What one call cost, attributed to ONE of its caller tags. Written by `domain/money` only, inside
    the same transaction as the money movement — never through `audit.py`, which drops rows.

    A builder reselling treg tags each call (`customer=cust_8123, workspace=ws_9`) and needs two
    things this table provides and JSON cannot: a per-call budget check that is an INDEXED aggregate
    (a Python fold over a day of ledger rows, per request, is the first thing that melts under a
    successful builder), and an invoice they can defend. `reconcile.py` checks these sums against the
    ledger so a divergence is caught rather than discovered on a customer's bill.

    ONE ROW PER TAG, each carrying the FULL call amount — the same dollar appears under `customer`
    and under `workspace`, exactly like cloud cost-allocation tags. So summing WITHIN a dimension
    reconciles to the org total, and summing ACROSS dimensions deliberately double-counts.

    `amount_micro` tracks the hold: the estimate while in flight, rewritten to the consumed figure at
    settle, and the row is deleted on release. A cap therefore counts in-flight work at its estimate
    and errs toward refusing, which is the right direction for money.
    """

    __table_args__ = (Index("ix_tagspend_org_dim_val_created_amount", "org_id", "dim", "val",
                            "created_at", postgresql_include=["amount_micro", "settled"]),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int
    dim: str  # the tag key, e.g. "customer"
    val: str  # the tag value, e.g. "cust_8123"
    # The hold this belongs to (== call_id). Kept after settle so a row can be traced back to its call.
    hold_id: str = Field(index=True)
    # False while the hold is open (amount is the ESTIMATE), True once settled (amount is CONSUMED).
    # An invoice reads settled rows only: an open hold is not spend, and billing it double-counts when
    # it settles. A cap reads both.
    settled: bool = Field(default=False)
    amount_micro: int = Field(default=0)
    created_at: NaiveUTC = Field(default_factory=_now, index=True)


class TagSpendDay(SQLModel, table=True):
    """One tag value's SETTLED `TagSpend` over one closed UTC day: the sum and the row count.

    A cache of rows that no longer change, so a monthly cap reads a few of these instead of every
    tag row of the month. A settled row is stamped with the instant it settled (or was folded), so
    once a day has ended no settled row is written into it; an open hold's row is not settled and
    is never rolled up (it moves to its settle day, or goes with its release). Written only by
    `domain.money.tag_rollup` through the `treg-worker tagspend rollup` cron; team deletion clears
    it with the team. No foreign key (AGENTS.md).
    """

    org_id: int = Field(primary_key=True)
    dim: str = Field(primary_key=True)
    val: str = Field(primary_key=True)
    day: str = Field(primary_key=True)  # YYYY-MM-DD, UTC, from TagSpend.created_at
    amount_micro: int = Field(default=0, sa_column=Column(BigInteger, nullable=False))
    calls: int = Field(default=0)
    updated_at: NaiveUTC = Field(default_factory=_now)


class TrialUsage(SQLModel, table=True):
    """How many trial-pool calls one team has taken from one provider's trial on one UTC day.

    The gate and the count are one conditional upsert (`domain.governance.trial_usage.take`), so
    concurrent calls cannot each read a figure under the allowance and together exceed it. A call
    takes its place before it goes upstream and gives it back unless the provider answered 2xx
    (`application.call.trial`). Written only by `domain.governance.trial_usage`; team deletion
    clears it with the team. No foreign key (AGENTS.md).
    """

    org_id: int = Field(primary_key=True)
    provider: str = Field(primary_key=True)
    day: str = Field(primary_key=True)  # YYYY-MM-DD, UTC, the day the place was taken
    used: int = Field(default=0)


class TagSpendRollupCursor(SQLModel, table=True):
    """Which days `TagSpendDay` holds. One row (`id = "tagspend"`): every UTC day in
    `[first_day, next_day)` is rolled up, completely, and no other day is. A cap read takes the
    days in that range from `TagSpendDay` and everything else from `TagSpend`.
    `rechecked_on` is the UTC day the last recount of the most recent rolled days ran."""

    id: str = Field(primary_key=True)
    first_day: str  # YYYY-MM-DD
    next_day: str   # YYYY-MM-DD; == first_day while nothing is rolled up
    rechecked_on: str | None = Field(default=None)
    updated_at: NaiveUTC = Field(default_factory=_now)


class TagBudget(SQLModel, table=True):
    """One builder-set limit on one tag value — `customer/cust_8123 = $5/day`.

    Keyed by (dim, val), so a call tagged `customer=cust_8123, workspace=ws_9` is checked against BOTH
    rows and budgets stack: a $50/day workspace and a $5/day user inside it are two rows, not a
    special case. The refusal names which one breached, because a builder running stacked budgets
    otherwise cannot tell them apart.

    Doubles as the REGISTRY that bounds cardinality. A row appears on first sighting of a pair, and
    only that miss path counts rows against the per-dimension limit — steady state is one indexed
    lookup. Builders never pre-register: no row means unlimited. Bounding at write is the only place
    it can be done, because a limit checked at report time is checked after the rows already exist.

    NOT a balance. One org, one balance; this table sets ceilings on a shared pot and never holds
    money of its own.
    """

    __table_args__ = (UniqueConstraint("org_id", "dim", "val", name="uq_tagbudget_org_dim_val"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    dim: str
    # The tag value this row governs, or `*` for the DIMENSION'S DEFAULT — the limit every value of
    # `dim` inherits unless it has an override. `*` can never collide with a real tag: the value
    # charset is [A-Za-z0-9._:-], so no caller can ever send it.
    val: str
    # True for a row the REGISTRY created on first sighting of a value (which is what keeps the
    # cardinality check a cheap lookup). Such a row is bookkeeping, not a decision: resolution skips
    # it so the dimension's default still applies, and the budgets list hides it. Setting any limit
    # on it flips this to False and makes it a real override.
    auto: bool = Field(default=False)
    # NULL = no ceiling on this axis. Caps are SOFT (see application/call/reserve.py
    # `_enforce_tag_budgets`): the figure they
    # test is an aggregate, not a materialized column, so concurrent calls can overshoot slightly.
    daily_cap_micro: int | None = Field(default=None, sa_type=BigInteger)
    monthly_cap_micro: int | None = Field(default=None, sa_type=BigInteger)
    calls_per_day: int = Field(default=-1)  # -1 = unlimited, mirroring Membership.daily_call_cap
    # "active" | "blocked". Blocking is the soft form of revocation — it needs no token management,
    # and it is checked before the idempotency replay so a blocked user cannot be served a cached
    # answer from before they were blocked.
    status: str = Field(default="active")
    note: str = Field(default="")
    created_at: NaiveUTC = Field(default_factory=_now)
    updated_at: NaiveUTC = Field(default_factory=_now)


class ReferralAffiliateEvent(SQLModel, table=True):
    """Durable affiliate operations, retained independently of account deletion."""

    __table_args__ = (
        UniqueConstraint("user_id", "user_created_at", "version", name="uq_referralaffiliateevent_user_version"),
        CheckConstraint("version > 0", name="ck_referralaffiliateevent_version"),
        CheckConstraint("length(trim(reason)) > 0 AND length(trim(principal)) > 0",
                        name="ck_referralaffiliateevent_reason_principal"),
    )

    operation_id: str = Field(primary_key=True)
    user_id: int = Field(index=True)
    user_created_at: NaiveUTC
    version: int
    previous_affiliate: bool
    affiliate: bool
    reason: str
    principal: str
    created_at: NaiveUTC = Field(default_factory=_now)


class Referral(SQLModel, table=True):
    """One person invited another, and what we owe for it. See referrals.py and
    docs/context/architecture/money.md.

    THE ROW IS THE IDEMPOTENCY GUARD, not `ledger.grant`. `grant(once=True)` checks
    `(org_id, kind)` with a SELECT and no backing unique index, so two concurrent redemptions
    can both miss it — fine for a signup promo that is retried, wrong for money owed to a third
    party. So referrals.py calls `grant(..., once=False)` and lets these two UNIQUE columns
    arbitrate instead, the same way `CreditBlock.stripe_payment_intent` arbitrates a topup and
    the conditional UPDATE arbitrates a reserve. Where two paths can read before either writes,
    the database has to be the one that says no.

    Status is a one-way ladder, and every terminal state is kept rather than deleted — a referral
    we refused is the record of WHY someone was not paid, which is the first thing asked when a
    user emails about a missing reward:

        pending    attributed at signup; the friend has not topped up yet. Owes nothing.
        qualified  the friend made their first paid top-up. Owes both bonuses, AFTER the hold.
        paid       both grants landed. `referrer_block_id` / `referred_block_id` name them.
        capped     qualified, but the referrer is already at their lifetime cap. Pays nothing.
        rejected   an abuse gate said no, or the funding payment was disputed/refunded inside
                   the hold window. `reject_reason` says which.
    """

    __table_args__ = (
        # An org can be referred exactly once, ever. This is what stops a second signup door, a
        # retried request, or two concurrent redemptions from paying the same bounty twice.
        UniqueConstraint("referred_org_id", name="uq_referral_referred_org"),
        # And one payment can fund at most one qualification, for the same reason `topup` keys on
        # the PaymentIntent: Stripe delivers at least once and prod runs more than one instance.
        UniqueConstraint("qualifying_payment_intent", name="uq_referral_qualifying_pi"),
        Index("ix_referral_status_qualified", "status", "qualified_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    code: str = Field(index=True)  # the code as typed, kept even if the referrer later changes theirs
    referrer_user_id: int = Field(foreign_key="user.id", index=True)
    referred_user_id: int = Field(foreign_key="user.id", index=True)
    referred_org_id: int = Field(foreign_key="org.id")  # unique — see __table_args__
    status: str = Field(default="pending", index=True)
    reject_reason: str = Field(default="")
    # The payment that qualified this referral. NULL while pending — and NULL is exempt from a
    # unique index, so any number of pending rows coexist happily.
    qualifying_payment_intent: str | None = Field(default=None)
    # Stripe's stable per-card id (`pm.card.fingerprint`). NOT card data — an opaque token that only
    # means anything inside our own Stripe account. It is the one signal that survives a fresh email
    # address, which is exactly the abuse this program invites. Stored here and nowhere else.
    card_fingerprint: str | None = Field(default=None, index=True)
    # The blocks the two grants created, so a payout can be traced back into the ledger by id.
    referrer_block_id: str | None = Field(default=None)
    referred_block_id: str | None = Field(default=None)
    referrer_reward_micro: int = Field(default=0)  # what was actually granted, not what was promised
    referred_reward_micro: int = Field(default=0)
    qualified_at: NaiveUTC | None = Field(default=None)
    paid_at: NaiveUTC | None = Field(default=None)
    created_at: NaiveUTC = Field(default_factory=_now, index=True)


class Project(SQLModel, table=True):
    """An optional sub-scope INSIDE an org — "one team roster, several projects".

    The org stays the hard isolation boundary (every query is still scoped by `org_id`); a project is
    a softer grouping on top of it. Deliberately a **label + ACL scope, not a namespace**: `Tool.name`
    remains unique per `(org_id, name)`, so no unique constraint had to be rebuilt and two projects
    cannot hold a same-named tool. `Tool.project_id` NULL means org-wide, which is what every tool
    that predates projects is — so this was purely additive.

    Secrets stay org-level on purpose: one shared credential legitimately backs tools in several
    projects, so scoping it would pose a question with no good answer.
    """

    __table_args__ = (UniqueConstraint("org_id", "slug", name="uq_project_org_slug"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int | None = Field(default=None, foreign_key="org.id", index=True)
    name: str
    slug: str = Field(index=True)  # the human handle inside the org
    created_by: str = Field(default="")
    created_at: NaiveUTC = Field(default_factory=_now)


class OAuthClient(SQLModel, table=True):
    """An MCP client that may ask treg for a token — ChatGPT, Claude Code, Cursor, anything.

    Two ways a client arrives here and ONE row shape afterwards, which is the point: everything
    downstream (authorize, consent, token) reads this table and never asks how the client got in.

    - **dcr** — dynamic client registration (RFC 7591). The client POSTs its name and redirect URIs
      and we mint an opaque `client_id`. This is what Claude Code and most clients do.
    - **cimd** — a client-id metadata document. The `client_id` IS an https URL that we fetch to
      learn the name and redirect URIs. This is what ChatGPT prefers.

    Supporting only one would lock the other family out, and we would not have noticed: the client
    we happened to test with first is the one that does not need registration.

    `redirect_uris` is the security-critical column. An authorization code is delivered to a redirect
    URI, so a client that could name an arbitrary one at authorize time could have codes posted to an
    attacker. They are fixed here at registration and matched EXACTLY later — no prefix matching,
    which is the classic way this check is defeated.
    """

    __table_args__ = (UniqueConstraint("client_id", name="uq_oauth_client_id"),)

    id: int | None = Field(default=None, primary_key=True)
    client_id: str
    kind: str = Field(default="dcr")            # "dcr" | "cimd"
    client_name: str = Field(default="")
    client_uri: str = Field(default="")
    logo_uri: str = Field(default="")
    redirect_uris: list = Field(default_factory=list,
                                sa_column=Column("redirect_uris", JSON, nullable=False))
    scope: str = Field(default="")
    created_at: NaiveUTC = Field(default_factory=_now)
    # cimd only: documents change, so a cached copy has to be refreshable rather than permanent.
    refreshed_at: NaiveUTC | None = Field(default=None)


class OAuthCode(SQLModel, table=True):
    """A one-time authorization code: the few seconds between a human approving and a client
    redeeming.

    Every field here exists to bind the code to the exact request that created it, because a code is
    a bearer credential travelling through a browser redirect — through the user's history, possibly
    a referrer header, possibly a proxy log.

    - `client_id` + `redirect_uri`: a code minted for one client, deliverable to one place. Without
      both, a code intercepted from one client could be redeemed by another.
    - `code_challenge`: PKCE. The redeemer must prove it knows the verifier, so a code stolen in
      transit is worthless to whoever stole it.
    - `resource`: what the user consented to, carried into the token's `aud`. This is what stops a
      grant for one MCP server working against another.
    - `org_id`: WHICH TEAM. A person may belong to several, and this is the answer they chose — not
      one the server guesses later.

    Rows are deleted on redemption rather than flagged. A used code that still exists is a race
    waiting for two redemptions to read it before either writes; deletion makes the database the
    arbiter, the same reasoning as the conditional UPDATE in `ledger.reserve`.
    """

    __table_args__ = (UniqueConstraint("code", name="uq_oauth_code"),)

    id: int | None = Field(default=None, primary_key=True)
    code: str
    client_id: str = Field(index=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    sso_org_id: int | None = Field(default=None)
    redirect_uri: str
    code_challenge: str = Field(default="")
    resource: str = Field(default="")
    scope: str = Field(default="")
    expires_at: NaiveUTC
    created_at: NaiveUTC = Field(default_factory=_now)


class OAuthGrant(SQLModel, table=True):
    """Mutable authority for one refresh-token family, separate from token provenance.

    A token row records the team that token was ISSUED under and is immutable after issuance. The
    family record records the team future tokens should spend from, which the user may change. These
    used to be one `org_id`, so moving a grant rewrote retired rows and a later reuse-detection audit
    blamed the destination team for a token that had actually been issued under the source team.

    `granted_at` is the consent time, not a rotation time. Rotation creates token rows; it does not
    create a new human authorization.
    """

    family_id: str = Field(primary_key=True)
    current_org_id: int = Field(foreign_key="org.id", index=True)
    sso_org_id: int | None = Field(default=None)
    granted_at: NaiveUTC = Field(default_factory=_now)


class OAuthRefresh(SQLModel, table=True):
    """A refresh token: the thing that keeps a connector working past the access token's hour.

    Stored as a HASH, like every other credential treg holds. A database copy is a database leak, and
    a refresh token is the long-lived half — the one worth stealing.

    **Rotation with reuse detection**, which is the whole reason this table has a `family_id`. Each
    refresh mints a replacement and retires the old row. If a retired token is ever presented again,
    two things are possible and we cannot tell them apart: a client retried after a dropped response,
    or somebody else has a copy. Treating that as ordinary would leave a thief with a working
    credential, so the entire family is revoked and the human signs in again. An interrupted client
    reconnects; a thief loses the token. The failure mode is inconvenience on one side and containment
    on the other, which is the right way round.

    `org_id` is immutable token provenance: the team this particular token was ISSUED under. Mutable
    family authority lives in `OAuthGrant.current_org_id`, so moving a grant cannot rewrite history.
    """

    __table_args__ = (UniqueConstraint("token_hash", name="uq_oauth_refresh_token"),)

    id: int | None = Field(default=None, primary_key=True)
    token_hash: str
    family_id: str = Field(index=True)      # every descendant of one grant shares this
    client_id: str = Field(index=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    resource: str = Field(default="")
    scope: str = Field(default="")
    expires_at: NaiveUTC
    created_at: NaiveUTC = Field(default_factory=_now)
    # Set when this row is superseded or killed. A row is kept rather than deleted precisely so a
    # replay can be RECOGNISED — deleting it would make a stolen token look merely unknown.
    retired_at: NaiveUTC | None = Field(default=None)
    retired_reason: str = Field(default="")


class IdempotentCall(SQLModel, table=True):
    """One remembered answer, so a retried call is not paid for twice.

    An agent retries far more than a person does. Most of those retries are already free: a 5xx, a
    timeout or a network error is never billed. The case this table exists for is narrower and worse
    — treg called the provider, the provider succeeded AND CHARGED US, and the response was lost on
    the way back. The agent retries, and without this we call the provider again and bill again.

    Remembering only that a key was "already billed" would not be enough: we would still make the
    second upstream call, so we would still pay the provider and would simply be absorbing the double
    cost instead of passing it on. The answer has to be replayed so the second request never leaves
    treg.

    **Scoped to the CALLER, never to the key alone.** Keys are chosen by clients, so the same string
    will be picked twice. Scoped by key alone that collision serves one team's response to another,
    which is the single failure here that leaks data instead of money.

    The caller is `membership_id`, because that is what every door already resolves to: a person's
    token, an agent token and an OAuth grant all become one `Membership` (see `Caller`). So one rule
    covers every case — the label belongs to whoever called — and it does not matter whether that is
    a human, an agent, or two agents inside one team.

    Per caller rather than per team on purpose. Two lazily-written agents in one team will both reach
    for `retry-1`; scoped per team they collide and the second gets a confusing refusal, scoped per
    caller they simply never meet. Nothing is given up: this is strictly narrower than per-team, so
    the cross-tenant leak stays closed. Stripe scopes per API key for the same reason.

    `request_fingerprint` catches a client reusing one key for a DIFFERENT request. That is a caller
    bug, and returning the old answer would hide it, so the mismatch is refused loudly instead.

    `status` is `pending` while the upstream call is in flight and `done` once stored. The pending row
    is written BEFORE the call, so two retries arriving together race on the unique constraint and the
    loser waits for the winner instead of making a second call. Same reasoning as the conditional
    UPDATE in `ledger.reserve`: where two paths read before either writes, the database has to be the
    one that says no.
    """

    __table_args__ = (
        UniqueConstraint("membership_id", "key", name="uq_idem_caller_key"),
        # The per-call expired-label sweep in `_claim_idempotent` (Alembic 0053).
        Index("ix_idempotentcall_membership_id_expires_at", "membership_id", "expires_at"),
        # Only rows that dropped their copy: the archive pruner's "still needed" read (Alembic 0066).
        Index("ix_idempotentcall_archive_live", "expires_at",
              postgresql_where=text("archive_content_hash IS NOT NULL"),
              sqlite_where=text("archive_content_hash IS NOT NULL")),
        # Only rows that dropped their copy: archive row retention's "a live retry replays from
        # this key" check (Alembic 0123).
        Index("ix_idempotentcall_archive_key_hash", "archive_key_hash",
              postgresql_where=text("archive_content_hash IS NOT NULL"),
              sqlite_where=text("archive_content_hash IS NOT NULL")),
    )

    id: int | None = Field(default=None, primary_key=True)
    # org_id is kept alongside the caller so the row is still org-scoped for deletion and audit.
    # The response cache cannot outlive its caller: once a membership is revoked nobody can replay
    # its key, so the membership foreign key cascades instead of blocking token revocation.
    org_id: int = Field(index=True)
    membership_id: int = Field(foreign_key="membership.id", ondelete="CASCADE", index=True)
    key: str = Field(index=True)
    request_fingerprint: str = Field(default="")
    endpoint_id: str = Field(default="")
    # The surface the label was taken on, `call` or `table`: a label never replays on the other
    # one. NULL on labels taken before it was kept (Alembic 0128), which replay as before.
    surface: str | None = Field(default=None)
    # The X-Treg-Call-Id the FIRST call returned. A replay hands this back rather than a fresh
    # reference, so a retry resolves to the row that actually holds the money.
    call_ref: str = Field(default="")
    status: str = Field(default="pending")     # "pending" | "done"
    # Only ever set for a METERED success. A team calling on its own key is billed by the provider,
    # not by us, and storing those responses would hold someone's data for a reason that helps nobody.
    response_status: int | None = Field(default=None)
    response_body: bytes | None = Field(default=None)
    response_media_type: str = Field(default="")
    charged_micro: int = Field(default=0)
    # `X-Treg-Route-Variant` of the first answer (`quality`, or `default` for a fallback): a replay
    # restates the order that ran then, which the rules published since may no longer give.
    route_variant: str | None = Field(default=None)
    created_at: NaiveUTC = Field(default_factory=_now)
    expires_at: NaiveUTC
    # Set when the hourly `treg-worker idempotency prune` dropped `response_body` because the archive
    # holds the same bytes (`ArchiveKey.key_hash`, `ArchiveSnapshot.content_hash`); a replay then
    # reads them from there, instead of the same answer being stored twice.
    archive_key_hash: str | None = Field(default=None)
    archive_content_hash: str | None = Field(default=None)
    # The object holding a large answer (`idempotency_object_min_bytes`); `response_body` is then
    # NULL. It is this row's alone. Expired rows leave it to the bucket's lifecycle rule.
    response_object: str | None = Field(default=None)


class Feedback(SQLModel, table=True):
    """A private team report, persisted before acknowledging receipt.

    call_ids and endpoint_id are submitted claims. verified_call_ids contains only references
    found in this team's audit or ledger; it verifies provenance, not the report's conclusion.
    """

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    user_email: str
    category: str = Field(index=True)
    message: str
    call_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    verified_call_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    endpoint_id: str | None = Field(default=None)
    # Attribution snapshot: never infer ownership from a current membership or lossy audit.
    tags: dict | None = Field(default=None, sa_column=Column("tags", JSON, nullable=True))
    created_at: NaiveUTC = Field(default_factory=_now)


class HubTool(SQLModel, table=True):
    """One version of a tool a maker published on the hub. A tool is
    made of other tools: either a JSON list of steps or a script that runs in a sandbox. The row
    stores the four files a maker ships (manifest, script, check, readme) plus what the runner
    and the catalog read straight off the row.

    `tool_id` is the callable id, `<team slug>.<name>`; one row per (tool_id, version). The
    newest `live` version serves `/call/<tool_id>`; `<tool_id>@N` pins one.
    """

    __table_args__ = (UniqueConstraint("tool_id", "version", name="uq_hubtool_id_version"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    tool_id: str = Field(index=True)                 # `<slug>.<name>`
    name: str
    version: int = Field(default=1)
    kind: str                                        # steps | script
    status: str = Field(default="unchecked")         # unchecked | live | failed | retired
    summary: str
    writes: bool = Field(default=False)
    price_micro: int = Field(default=0)              # the seller's price per successful run
    manifest: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    script: str | None = Field(default=None)         # run.js, script road only
    check: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    readme: str = Field(default="")
    created_by: str = Field(default="")              # the maker's email
    created_at: datetime = Field(default_factory=_now)
    # The check run's verdict: {status, run_id, checked_at,
    # error?, trace?}. Declared LAST to match the migration's ALTER TABLE append position.
    check_result: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # The maker's uploaded CSV: at most 5 MB, read-only after
    # upload, a replacement is a new version; the script reads it as ctx.data. Declared LAST
    # (migration 0037).
    data: str | None = Field(default=None)
    # Flipped without a version bump. Whether the tool is in
    # catalog search is not a version's switch: it is the tool's HubListing row.
    listed: bool = Field(default=False)              # UNREAD since migration 0050 (expand-only); use HubListing
    public_log: bool = Field(default=True)           # true = the share page shows the recent-runs log


class HubListing(SQLModel, table=True):
    """A hub tool's place in catalog search: the
    maker requests it, a superadmin approves or rejects it. One row per tool, not per version, so
    the listing stays while each new version waits for its own review; unlisting deletes the row, and listing again
    is a new request. Only `approved` puts the tool in search."""

    tool_id: str = Field(primary_key=True)           # `<slug>.<name>`
    org_id: int = Field(foreign_key="org.id", index=True)
    state: str = Field(default="requested", index=True)   # requested | approved | rejected
    reason: str = Field(default="")                  # the admin's words on a rejection, for the maker
    requested_by: str = Field(default="")            # the maker's email
    requested_at: datetime = Field(default_factory=_now)
    decided_by: str = Field(default="")              # the superadmin's email
    decided_at: datetime | None = Field(default=None)
    # The catalog job treg approved for it (round 3): the tool then sits beside that job's providers
    # in catalog_get. "" = in search, but beside nobody. Set only by an approval.
    capability: str = Field(default="", index=True)
    # An update to an approved tool waits for review (round 4): a new version (`pending_version`,
    # its HubTool row in status `review`) and/or a new price (`pending_pricing`, {"price_usd": N}).
    # The approved version and price keep serving until treg approves; a rejection leaves them and
    # says why in `update_reason`.
    pending_version: int = Field(default=0)
    pending_pricing: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    update_reason: str = Field(default="")
    # Set by the first approval and never cleared: an approved tool stays
    # under review for good. Unlisting it only hides it (state `unlisted`); its new versions and
    # prices still wait, so "approve, unlist, change" is not a way round the review.
    reviewed: bool = Field(default=False)


class HubRun(SQLModel, table=True):
    """One run of a hub tool: who called, which version, what ran, what it cost. Kept 30 days.
    Every step is ALSO an ordinary CallRecord under `{run_id}:s{n}`, so nothing here is a second
    source of truth for money — the ledger holds the holds and settles; this row holds the trace
    a caller and a maker read."""

    id: int | None = Field(default=None, primary_key=True)
    run_id: str = Field(index=True)                  # `r_<hex>`, also the parent call_ref
    tool_id: str = Field(index=True)
    version: int
    caller_org_id: int = Field(foreign_key="org.id", index=True)
    maker_org_id: int = Field(index=True)
    caller_email: str = Field(default="")
    status: str                                      # ok | failed | stopped
    steps: int = Field(default=0)                    # steps counted against the caps (items included)
    cost_micro: int = Field(default=0)               # what the steps charged the caller
    price_micro: int = Field(default=0)              # the seller's price paid
    duration_ms: int = Field(default=0)
    inputs: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))   # secrets masked
    trace: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    log: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    error: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    started_at: datetime = Field(default_factory=_now, index=True)
    finished_at: datetime | None = Field(default=None)
    # The run's answer, for the caller's run page; only for
    # successful runs, capped by the runner's 2 MB output rule. Declared LAST (migration 0029).
    output: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
class FeedbackHandling(SQLModel, table=True):
    """Internal admin state. Only treg-internal writes; absence means open/version zero."""

    __table_args__ = (
        CheckConstraint("status IN ('open', 'investigating', 'resolved', 'rejected')", name="ck_feedbackhandling_status"),
        CheckConstraint("version >= 0", name="ck_feedbackhandling_version"),
        Index("ix_feedbackhandling_status_feedback_id", "status", "feedback_id"),
    )
    feedback_id: int = Field(primary_key=True, foreign_key="feedback.id", ondelete="CASCADE")
    status: str = Field(default="open")
    assignee: str | None = Field(default=None)
    version: int = Field(default=0)
    updated_at: NaiveUTC = Field(default_factory=_now)


class FeedbackHandlingEvent(SQLModel, table=True):
    """Append-only internal handling history; no caller-facing API exposes these notes."""

    __table_args__ = (
        UniqueConstraint("feedback_id", "version", name="uq_feedbackhandlingevent_version"),
        CheckConstraint("version > 0", name="ck_feedbackhandlingevent_version"),
        CheckConstraint("from_status IN ('open', 'investigating', 'resolved', 'rejected') AND to_status IN ('open', 'investigating', 'resolved', 'rejected')", name="ck_feedbackhandlingevent_status"),
        CheckConstraint("source IN ('web', 'api')", name="ck_feedbackhandlingevent_source"),
        CheckConstraint("to_status NOT IN ('resolved', 'rejected') OR to_status = from_status OR length(trim(note)) > 0", name="ck_feedbackhandlingevent_closure_note"),
    )
    id: str = Field(primary_key=True)  # UUID generated by the internal admin server
    feedback_id: int = Field(foreign_key="feedback.id", ondelete="CASCADE")
    version: int
    from_status: str
    to_status: str
    from_assignee: str | None = Field(default=None)
    to_assignee: str | None = Field(default=None)
    note: str = Field(default="")
    links: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    actor: str
    source: str
    created_at: NaiveUTC = Field(default_factory=_now)


class CallReview(SQLModel, table=True):
    """One private usefulness rating per catalog call, attributed by the server."""

    __table_args__ = (Index("ix_callreview_endpoint_id_created_at", "endpoint_id", "created_at"),)

    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    user_email: str
    call_id: str = Field(unique=True, index=True)
    endpoint_id: str = Field(index=True)
    provider: str | None = Field(default=None)
    routed_via: str | None = Field(default=None)
    invited: bool = Field(default=False)
    client: str = Field(default="")
    usefulness: str
    reason: str | None = Field(default=None)
    created_at: NaiveUTC = Field(default_factory=_now)
    # Jev's judgements of `reason` (`application.review_judge`), each written once and on its own:
    # the probability it names or identifies a person (gates public quotes), and the codebook
    # codes for what a `partly` or `not_useful` review blames or a `useful` one praises.
    person_p: float | None = Field(default=None)
    privacy_judged_at: NaiveUTC | None = Field(default=None)
    primary_code: str | None = Field(default=None)
    secondary_code: str | None = Field(default=None)
    codebook_version: str | None = Field(default=None)
    code_judged_at: NaiveUTC | None = Field(default=None)
    # What the codes were judged from (`application.review_judge`): NULL or "reason" (an upgrade with
    # the call's answer may follow), "answer", or "reason_final" (no answer can be shown). An answer
    # not readable yet is tried again from `answer_retry_at`, backing off with `answer_attempts`.
    # A `useful` review, never upgraded, keeps there its back-off while Jev cannot code its reason.
    code_basis: str | None = Field(default=None)
    answer_retry_at: NaiveUTC | None = Field(default=None)
    answer_attempts: int | None = Field(default=None)


class CallMark(SQLModel, table=True):
    """What an agent found wrong (or confirmed right) in one call's answer, after checking it.

    Append-only: a correction or withdrawal is a new row naming the one it `replaces`. `items`
    holds what the caller claimed, per row `index` and `field`; an index is a position in the
    answer the caller saw and is not attributed to a routed child. `checked` is how many rows the
    caller looked at, never a denominator for an error rate. `note` is private: never published.
    """

    __table_args__ = (
        Index("ix_callmark_endpoint_id_created_at", "endpoint_id", "created_at"),
        Index("ix_callmark_org_id_content_hash", "org_id", "content_hash", unique=True),
    )

    id: int | None = Field(default=None, primary_key=True)
    # No foreign keys (AGENTS.md): team deletion clears these rows (ORG_SCOPED_MODELS).
    org_id: int = Field(index=True)
    user_email: str
    call_id: str = Field(index=True)
    endpoint_id: str
    provider: str | None = Field(default=None)
    credential_tier: str | None = Field(default=None)
    client: str = Field(default="")
    basis: str
    items: list[dict] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    checked: int | None = Field(default=None)
    evidence_call_id: str | None = Field(default=None)
    evidence_verified: bool = Field(default=False)
    note: str | None = Field(default=None)
    replaces: int | None = Field(default=None)
    # The review whose `rows` this mark records (POST /reviews); None for a mark sent on its own.
    review_id: int | None = Field(default=None)
    tags: dict | None = Field(default=None, sa_column=Column("tags", JSON, nullable=True))
    content_hash: str
    created_at: NaiveUTC = Field(default_factory=_now)


class CallComparison(SQLModel, table=True):
    """Historical vendor comparisons retained for existing rows and team or archive erasure."""

    __table_args__ = (
        Index("ix_callcomparison_org_id_status_created_at", "org_id", "status", "created_at"),
        Index("ix_callcomparison_org_id_capability_created_at", "org_id", "capability", "created_at"),
        Index("ix_callcomparison_created_at", "created_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    # No foreign keys: team deletion clears these rows through ORG_SCOPED_MODELS.
    org_id: int
    user_email: str
    call_ref: str = Field(unique=True, index=True)
    capability: str
    a_endpoint: str
    a_provider: str
    b_endpoint: str | None = Field(default=None)
    b_provider: str
    b_call_ref: str | None = Field(default=None)
    b_cost_micro: int = Field(default=0, sa_type=BigInteger)
    input: str = Field(default="", sa_type=Text)
    a_body: str = Field(default="", sa_type=Text)
    b_body: str = Field(default="", sa_type=Text)
    # The parts stored cut at their limit: a comma list of input, a, b ("" = none).
    truncated: str = Field(default="")
    first: str = Field(default="a")      # a | b: which answer is shown as answer 1
    status: str = Field(default="ready")  # pending | ready | failed | decided
    choice: str | None = Field(default=None)  # a | b | tie | both_bad
    reason: str | None = Field(default=None)
    client: str = Field(default="")
    created_at: NaiveUTC = Field(default_factory=_now)
    decided_at: NaiveUTC | None = Field(default=None)
    # Jev's stored verdict, apart from the agent's `choice`: a | b |
    # tie | both_bad, or split when its two orders disagreed. `jev_orders` is its verdict with A
    # shown first, then with B first; a pair not judged yet backs off with `jev_retry_at`.
    jev_choice: str | None = Field(default=None)
    jev_orders: str | None = Field(default=None)
    jev_version: str | None = Field(default=None)
    jev_judged_at: NaiveUTC | None = Field(default=None)
    jev_retry_at: NaiveUTC | None = Field(default=None)
    jev_attempts: int | None = Field(default=None)


class CompareAttemptDay(SQLModel, table=True):
    """Historical daily comparison attempt and spend totals shared across teams."""

    day: str = Field(primary_key=True)
    attempts: int = Field(default=0)
    spent_micro: int = Field(default=0, sa_column=Column("spent_micro", BigInteger, nullable=False,
                                                        server_default="0"))


class Media(SQLModel, table=True):
    """A reference file a member hosted for a vendor to fetch (`treg host`): the image, voice clip
    or video an AIGC endpoint takes as a public URL. The bytes live in the object store under
    `object_key`, or in `body` when the registry keeps them in the database; they expire by TTL and
    are served by an opaque token that names no org or file. See docs/context/architecture/media.md.
    """

    __table_args__ = (Index("ix_media_org_created", "org_id", "created_at"),)
    id: int | None = Field(default=None, primary_key=True)
    token: str = Field(unique=True, index=True)
    org_id: int = Field(foreign_key="org.id")
    content_type: str
    size: int = Field(default=0)
    body: bytes | None = Field(default=None)
    object_key: str | None = Field(default=None)
    created_at: NaiveUTC = Field(default_factory=_now)
    expires_at: NaiveUTC = Field(index=True)


class ToolRequest(SQLModel, table=True):
    """A "the catalog doesn't have X" report — filed from the catalog page, the CLI, or by an
    agent mid-search over MCP. Demand signal for which provider to key next; reviewed by querying
    this table (a Slack notifier may hang off the insert later, but the row is the record).

    Deliberately anonymous-friendly: an agent that just got zero results usually holds no token,
    and a signup wall here would cost us exactly the signal we want. So identity fields are
    nullable, the endpoint is open, and per-IP rate limiting (ratestore) is the abuse valve.
    """

    id: int | None = Field(default=None, primary_key=True)
    # Filled when the caller was authenticated (session or token); NULL for anonymous filings.
    org_id: int | None = Field(default=None, foreign_key="org.id", index=True)
    user_email: str = Field(default="")
    # What they wanted: free-text capability/provider ("Ahrefs backlinks", "weather API"), plus the
    # search query that came up empty — auto-filled by agents, the best dedup/priority signal.
    capability: str = Field(index=True)
    query: str = Field(default="")
    note: str = Field(default="")
    contact: str = Field(default="")  # optional reach-back (email/handle); free text, unverified
    source: str = Field(default="web", index=True)  # web | cli | mcp | claude-connector | api
    status: str = Field(default="open", index=True)  # open | done | dismissed — flipped by hand
    created_at: NaiveUTC = Field(default_factory=_now, index=True)


class SearchMiss(SQLModel, table=True):
    """A catalog search that returned NOTHING — the demand signal one step before a ToolRequest.

    Most agents that miss never file a request; they just rephrase or leave. The queries themselves
    are the record of what the catalog was asked for and couldn't answer — the raw material for
    deciding what to ingest next and for spotting discovery failures (the capability exists but the
    words used to ask for it don't match). Written fire-and-forget through `audit` — losing a row
    under load costs analytics, never a search.

    Deliberately identity-free: the search endpoints are open, most missing callers hold no token,
    and the query text is the signal — who asked matters only once they file a ToolRequest.
    """

    id: int | None = Field(default=None, primary_key=True)
    query: str  # the search text that matched nothing, capped by the writer
    # api (HTTP /catalog/search: web + CLI) | mcp | claude-connector
    source: str = Field(default="api", index=True)
    created_at: NaiveUTC = Field(default_factory=_now, index=True)
    # web-find only: why the answer was empty - gap (the catalog lacks it) | not_task | judge_off |
    # scope (a shelf's find read that shelf only)
    reason: str | None = Field(default=None)
    # web-find only: the engine whose answer was served and empty (v1 | v2); a shadow files no miss
    engine: str | None = Field(default=None)


class SearchLog(SQLModel, table=True):
    """One judged catalog search: an agent's search (MCP `catalog_search`, the CLI's
    `/catalog/search?engine=agent`) while the job-first answer runs (`application.catalog_search`),
    or one web find (`application.catalog_find`). What the lexical ranker answered, what the judge
    answered, and what was SHOWN, so a later `call` by the same caller to a row (or a job) on the
    page can be read as the outcome. `baseline_total` (0 = the lexical gate admitted nothing) is
    the stratum.

    Carries identity, unlike `SearchMiss`, because the caller's later call is the outcome; an
    anonymous row has no outcome to join. Written fire-and-forget through `audit.record_search`;
    a dropped row costs one sample, never a search. The judge's timings and errors ride along.

    `mode`, `arm`, `baseline_ids` and `differs` are legacy: the agent search experiment that filled
    them is gone, and agent rows leave them empty. A web find still writes its own fixed values.
    """

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=_now, index=True)
    source: str = Field(default="mcp", index=True)          # mcp | claude-connector | cli | web-find
    query: str                                               # capped by the writer
    org_id: int | None = Field(default=None, index=True)
    user_email: str | None = Field(default=None)
    mode: str = ""                                           # legacy; a web find writes `find`
    arm: str = ""                                            # legacy; a web find writes `judged`
    # legacy; a web find writes its candidates' ids
    baseline_ids: list | None = Field(default=None, sa_column=Column("baseline_ids", JSON, nullable=True))
    # [[endpoint_id, probability], ...]: a v1 find's kept rows, in the order shown
    judged: list | None = Field(default=None, sa_column=Column("judged", JSON, nullable=True))
    # [[endpoint_id, owner, job], ...] — the page actually served; owner is baseline | judged | both
    # (| name | hub), job the row's capability so a later call to any vendor of it can be credited
    shown: list | None = Field(default=None, sa_column=Column("shown", JSON, nullable=True))
    baseline_total: int = 0                                  # lexical matches before the page cut
    differs: bool = False                                    # legacy
    judge_ms: int | None = Field(default=None)
    judge_tokens_in: int | None = Field(default=None)
    judge_tokens_out: int | None = Field(default=None)
    judge_error: str | None = Field(default=None)            # timeout | http_<status> | <exception>; None = answered
    # which engine answered (v1 | v2; a web find in shadow writes one row for each; an agent row
    # only for v2), and v2's own readings - the judge's platform pick and name probability, the
    # recall's time, and every unit it read as [kind, id, probability]
    engine: str | None = Field(default=None)
    platform_choice: str | None = Field(default=None)
    platform_conf: float | None = Field(default=None)
    name_p: float | None = Field(default=None)
    recall_ms: int | None = Field(default=None)
    embed_ms: int | None = Field(default=None)
    embed_error: str | None = Field(default=None)
    units: list | None = Field(default=None, sa_column=Column("units", JSON, nullable=True))
    # the verdict a v2 answer ended on, the reason after a colon where there is one
    # (strong | closest | name | none:gap | keyword | keyword:not_task ...); None for v1
    verdict: str | None = Field(default=None)
    # an agent search's id, also on its `catalog_search_called` event
    search_id: str | None = Field(default=None)
    task: str | None = Field(default=None)                   # the caller's whole job, in its own words; capped


class CapacityPolicy(SQLModel, table=True):
    """How one treg-owned provider account (tier 4) is funded and metered — written by the capacity
    worker only (`treg-worker capacity sweep`), never by the call path.

    One row per platform-key slot plus one per overflow aggregator (`overflow:orthogonal`, …): the
    aggregators are prepaid accounts that run dry exactly like a vendor's. `capacity_type` says what
    the provider meters (cash, credits, requests, a resetting quota, a flat subscription) and
    `source` how we learn it (its free account API, response headers, a calculation, a hand entry,
    nothing). `unknown`/`none` are honest defaults for a provider nobody has classified yet — a
    sweep flags them rather than inventing a number. Numbers only: no key or payment detail lives
    here.
    """

    provider: str = Field(primary_key=True)
    capacity_type: str = Field(default="unknown")  # cash | credits | requests | monthly_quota | rolling_quota | subscription | unknown
    source: str = Field(default="none")             # api | headers | calculated | manual | none
    funding_mode: str = Field(default="unknown")    # auto_recharge | auto_upgrade | manual | quota_reset | unknown
    auto_funding_enabled: bool = Field(default=False)
    auto_funding_verified_at: NaiveUTC | None = Field(default=None)
    auto_trigger_below: float | None = Field(default=None)  # in the provider's own unit
    auto_amount: float | None = Field(default=None)
    auto_ceiling: float | None = Field(default=None)
    target_runway_days: int = Field(default=30)
    warn_days: int = Field(default=14)
    urgent_days: int = Field(default=7)
    critical_days: int = Field(default=3)
    # micro-USD per provider unit, NULL = unknown (never invent a dollar figure from it)
    usd_per_unit_micro: int | None = Field(default=None)
    owner_email: str = Field(default="")
    dashboard_url: str = Field(default="")
    runbook: str = Field(default="")
    overflow_allowed: bool = Field(default=True)
    # {"limit": int, "window_s": int, "source": "headers|docs|observed"} — the burst limit
    rate_limit: dict | None = Field(default=None, sa_column=Column("rate_limit", JSON, nullable=True))
    # {"limit": int, "period": "day|month|billing", "resets_at_rule": str} — the period allowance
    quota: dict | None = Field(default=None, sa_column=Column("quota", JSON, nullable=True))
    enabled: bool = Field(default=True)  # a slot with no key in the env is imported disabled
    created_at: NaiveUTC = Field(default_factory=_now)
    updated_at: NaiveUTC = Field(default_factory=_now)


class CapacitySnapshot(SQLModel, table=True):
    """One observation of what a provider says treg's account has left. Appended by every sweep
    (and later by header capture); never updated. `remaining`/`total` are in the provider's own
    `unit` — only DataForSEO and TikHub speak dollars. A failed collector is still a row, with
    `error` set and `confidence='stale'`, so an outage is visible as a gap in the curve rather than
    as silence. Contains numbers and a short note only — never a credential or payment detail.
    """

    id: int | None = Field(default=None, primary_key=True)
    provider: str = Field(index=True)
    observed_at: NaiveUTC = Field(default_factory=_now, index=True)
    remaining: float | None = Field(default=None)
    total: float | None = Field(default=None)
    unit: str = Field(default="")
    resets_at: NaiveUTC | None = Field(default=None)
    source: str = Field(default="api")           # api | headers | calculated | manual
    confidence: str = Field(default="exact")     # exact | estimate | stale
    note: str = Field(default="")
    error: str = Field(default="")


class OverflowRoute(SQLModel, table=True):
    """One `(endpoint_id, aggregator)` pair: the same vendor endpoint served through a treg-owned
    aggregator account (tier 4b, `platform-overflow`) when our direct account is out.

    Filled by the worker's `treg-worker overflow sync` — never by hand, never by the call path.
    `enabled` is DERIVED by `domain.capacity.routes.eligible` at sync time (same unit, ratio ≤ 4,
    platform-eligible, policy allows, verified < 7 days ago); the call path only ever reads it.
    Prices are the aggregator's list price in micro-USD: the caller pays exactly that, 0% markup,
    disclosed in-band.
    """

    endpoint_id: str = Field(primary_key=True)
    aggregator: str = Field(primary_key=True)   # orthogonal | monid
    provider: str = Field(index=True)
    method: str
    path: str
    agg_slug: str            # the aggregator's name for the vendor (api slug / provider id)
    agg_path: str            # the aggregator's spelling of the vendor path
    agg_price_micro: int | None = Field(default=None)
    agg_unit: str = Field(default="call")       # call | result
    ratio: float | None = Field(default=None)   # agg price / our per-event price
    single_result: bool | None = Field(default=None)  # a per-result aggregator route that returns ≤ 1 record
    enabled: bool = Field(default=False, index=True)
    disabled_reason: str = Field(default="")
    matched_at: NaiveUTC | None = Field(default=None)
    last_verified_at: NaiveUTC | None = Field(default=None)
    updated_at: NaiveUTC = Field(default_factory=_now)


class OverflowSpend(SQLModel, table=True):
    """Per-aggregator, per-UTC-day overflow accounting: what the aggregator charged treg
    (`cost_micro`) and the delta against what the caller would have paid direct (`delta_micro`,
    may be negative). Written only by `application/call/overflow_budget.py`, in
    short transactions of its own (allowlist entry `overflow_budget`). The
    $20/day/aggregator budget (`Settings.overflow_daily_budget_usd`) is checked against it before a
    child hold is placed. Not money: balances move only through domain/money.
    """

    aggregator: str = Field(primary_key=True)
    day: str = Field(primary_key=True)  # YYYY-MM-DD, UTC
    calls: int = Field(default=0)
    cost_micro: int = Field(default=0)
    delta_micro: int = Field(default=0)
    updated_at: NaiveUTC = Field(default_factory=_now)


class ArchiveKey(SQLModel, table=True):
    """One logical question the platform has answered at least once — the archive's index row.

    The key hash comes from `archive.cache_key`: method + endpoint + canonical URL/query/body,
    credentials and transport noise excluded. One row carries everything the timer learner and the
    pruner need about this question: when it was last fetched, how it has changed across
    refetches, how often callers ask (heat), and which JSON paths turned out to be noise.

    **Scoped by the key itself.** Every catalog answer the policy allows is recorded, whichever
    credential made the call, but WHOSE question it is (`archive.sharing`) is folded into the
    key hash: a platform-key answer is public and one team's fetch may warm another team's hit;
    an own-credential answer lives under an org-scoped key (or a connection-scoped one on an
    `own_account` endpoint) that nobody else ever computes, and reaches the public key only where
    the endpoint declares `cache.sharing: public`. `scope` names that kind of key ("org", "conn",
    NULL = public, including every key from before the column).
    `ArchiveKeyOrg` remembers which teams have paid for which question so a repeat
    hit can be priced.

    Timer state is AIMD (grow slowly on stability, shrink fast on change): `ttl_s` is the current
    per-key timer, adjusted by the learner on every refetch outcome. `change_seen` / `stable_seen`
    count eligible observations. Only found-to-found comparisons can count stable; explicit
    appearance/disappearance counts changed. Comparisons use raw hashes without changing stored
    bytes. `volatile_paths` is a retired column retained for schema compatibility.
    """

    __table_args__ = (UniqueConstraint("key_hash", name="uq_archive_key_hash"),)

    id: int | None = Field(default=None, primary_key=True)
    key_hash: str                                 # sha256 from archive.cache_key
    endpoint_id: str = Field(index=True)           # catalog endpoint id — policy + report joins
    provider: str = Field(default="")              # copied from the endpoint; grouped on, never searched by
    policy: str = Field(default="forbidden")       # effective policy when last written (see archive)
    # AIMD timer
    ttl_s: int = Field(default=0)                  # current per-key timer; 0 = no serving opinion yet
    fetched_at: NaiveUTC = Field(default_factory=_now)  # newest snapshot's fetch time
    # Change statistics (the learner's evidence)
    change_seen: int = Field(default=0)            # eligible observations classified changed
    stable_seen: int = Field(default=0)            # positive observations classified stable
    last_changed_at: NaiveUTC | None = Field(default=None)
    volatile_paths: list = Field(default_factory=list, sa_column=Column(JSON))
    # Demand (what the pruner reads)
    heat: float = Field(default=0.0)               # decayed request rate, updated on each hit/miss
    last_requested_at: NaiveUTC | None = Field(default=None)
    created_at: NaiveUTC = Field(default_factory=_now)
    # The pre-injection request shape of the question.
    # Credentials cannot appear here: injection happens inside the relay, after this shape is
    # fixed. Declared LAST to match the migration's ALTER TABLE append position. `req_body` is
    # read only through `archive.stored_request_body`: a large body is a marker, not the bytes.
    req_method: str = Field(default="")
    req_url: str = Field(default="")
    req_body: bytes | None = Field(default=None)
    # Only the headers that KEY (Accept / Accept-Language, when the caller sent them): the worker
    # must replay them or its recording lands under a different key than the caller's question.
    req_headers: dict = Field(default_factory=dict, sa_column=Column(JSON))

    # Null state marks legacy keys, classified lazily. The pointer belongs to this key and
    # names the last found/empty observation; errors cannot replace decisive evidence.
    # No cyclic FK: archive owns both writes, validates key_id, and never deletes snapshots.
    result_state: str | None = Field(default=None)
    result_snapshot_id: int | None = Field(default=None)
    # Detect writes from an older binary that did not maintain the result decision.
    result_observed_version: int | None = Field(default=None)
    # "org" | "conn" for a private key (see archive.scope_tags); NULL = public. Declared LAST
    # (migration 0039).
    scope: str | None = Field(default=None)


class ArchiveSnapshot(SQLModel, table=True):
    """One historical answer. Cache eligibility is tracked separately on ArchiveKey.

    Bytes are kept VERBATIM: strict comparison uses raw hashes; legacy noise detection only
    operates on a comparison copy. A hit replays exactly what the vendor sent (relay faithfulness,
    extended through time). `content_hash` (sha256 of the raw body) deduplicates: consecutive
    identical answers add a version row but reference the same bytes via `body_of` instead of
    storing them again — the history of "asked on these dates, same answer" is itself data.

    Bodies live in Postgres, the IdempotentCall precedent (a paid answer worth keeping is already
    stored there today); `body` is NULL when `body_of` points at the row that carries the bytes.
    Oversized bodies are skipped by the recorder, not truncated — a half answer is worse than none.

    Old versions of a `transient`-policy key are prunable; an `archive`-policy key keeps its
    history — that difference is enforced by the (future) worker's pruning pass, not by schema.
    """

    __table_args__ = (
        UniqueConstraint("key_id", "version", name="uq_archive_snapshot_version"),
        Index("ix_archive_snapshot_content", "content_hash"),
        # Partial index for the report's "refreshes today" count — only refresh-origin rows.
        Index("ix_archivesnapshot_refresh_fetched", "fetched_at",
              postgresql_where=text("origin = 'refresh'"), sqlite_where=text("origin = 'refresh'")),
        # Partial index for "the keys this team fetched on its own credential" (archive erasure,
        # run by every team deletion) — NULL on every platform-key snapshot, most of the table.
        Index("ix_archivesnapshot_origin_org", "origin_org_id",
              postgresql_where=text("origin_org_id IS NOT NULL"),
              sqlite_where=text("origin_org_id IS NOT NULL")),
    )

    id: int | None = Field(default=None, primary_key=True)
    key_id: int = Field(foreign_key="archivekey.id")
    version: int = Field(default=1)                # 1..N within the key, newest = max
    status_code: int = Field(default=200)
    media_type: str = Field(default="")
    content_hash: str                              # sha256 of the RAW body (dedup identity)
    body: bytes | None = Field(default=None)       # verbatim bytes, or NULL when body_of is set
    # An archivesnapshot.id in the same key, deliberately not a foreign key (alembic 0094).
    body_of: int | None = Field(default=None)
    size_bytes: int = Field(default=0)             # of the raw body, even when deduplicated
    fetched_at: NaiveUTC = Field(default_factory=_now)
    # Who triggered the fetch: "caller" (a real request) | "async_terminal" (a task's answer).
    origin: str = Field(default="caller")
    # How `body` is stored on disk: NULL = raw bytes (all rows before 0014), "zlib" = compressed.
    # Readers unpack; size_bytes and content_hash always describe the RAW bytes. Declared LAST to
    # match the migration's ALTER TABLE append position.
    enc: str | None = Field(default=None)


    # NULL is a legacy DB row. R2 objects are addressed directly by content_hash.
    body_storage: str | None = Field(default=None)
    # The team whose OWN credential fetched this answer; NULL when treg's platform key did.
    # Provenance for the admin views - what confines the answer is the KEY's scope, not this
    # column. Declared LAST (migration 0039).
    origin_org_id: int | None = Field(default=None)
    # The response headers this answer's settlement reads (a v2 row's `settle.reported.header`),
    # as {name: raw value}; {} when the provider sent none. NULL when nothing was recorded: the
    # row reads no header, or the snapshot predates the column. A hit settles from it. Declared
    # LAST (migration 0138).
    reported_headers: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))


class ArchiveKeyOrg(SQLModel, table=True):
    """Which teams have paid for which archived question - the repeat-hit pricing ledger's index.

    One row per (org, key): written inside the metered settle transaction the first time a team's
    call on that question is billed, live or hit, and bumped on every later billed call. A hit
    whose row already exists is a REPEAT for that team and settles at
    `archive_hit_repeat_price_percent` of the live price (`archive.md`, "Pricing a hit"). Keyed by
    `key_hash` rather than `ArchiveKey.id` because the hash is known on the call path before the
    background recorder has created the key row. Written only by `archive`.

    The primary key is (org, key_hash), so a mark takes no number from a sequence. `id` is the
    retired surrogate key: nullable, without a default, written only by code older than revision
    0121 during a rolling deploy, and read by nothing (`archive.md`, "Pricing a hit").
    """

    id: int | None = Field(default=None)
    org_id: int = Field(primary_key=True)
    key_hash: str = Field(primary_key=True, index=True)
    first_call_at: NaiveUTC = Field(default_factory=_now)
    last_call_at: NaiveUTC = Field(default_factory=_now)
    calls: int = Field(default=1)


class ArenaRun(SQLModel, table=True):
    """Private, bounded Arena run. Encrypted payload owns the frozen plan and result snapshots."""
    __table_args__ = (UniqueConstraint("org_id", "user_id", "request_key", name="uq_arena_request"),)
    id: str = Field(primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    user_id: int = Field(index=True)  # provenance; survives membership removal without granting access
    request_key: str
    fingerprint: str
    capability: str
    mode: str
    state: str = "running"
    payload: str
    created_at: NaiveUTC = Field(default_factory=_now)
    deadline_at: NaiveUTC
    expires_at: NaiveUTC = Field(index=True)
    cancel_requested: bool = False
    revealed_at: NaiveUTC | None = None


class WebArenaRun(SQLModel, table=True):
    """Private Web Arena quote, attempts, and result checks in one encrypted payload."""
    id: str = Field(primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    user_id: int = Field(index=True)
    task: str
    mode: str
    state: str
    payload: str
    created_at: NaiveUTC = Field(default_factory=_now, index=True)
    deadline_at: NaiveUTC
    expires_at: NaiveUTC = Field(index=True)
    cancel_requested: bool = False


class WebArenaPublication(SQLModel, table=True):
    """Content-free live totals, read without running providers."""
    id: str = Field(primary_key=True)
    kind: str = Field(index=True)
    version: str
    payload: dict = Field(sa_type=JSON)
    created_at: NaiveUTC = Field(default_factory=_now)


class WebArenaJudgeBudget(SQLModel, table=True):
    """Daily Jev admission counter; one global row and one row per user."""
    id: str = Field(primary_key=True)
    calls: int = 0


class WebArenaCallDayStat(SQLModel, table=True):
    """Content-free, uncached provider-call observations for one endpoint and UTC day."""
    __table_args__ = (UniqueConstraint("endpoint_id", "day", name="uq_webarenacalldaystat_endpoint_day"),)
    id: int | None = Field(default=None, primary_key=True)
    endpoint_id: str = Field(index=True)
    day: str = Field(index=True)
    calls: int = 0
    decided: int = 0
    hits: int = 0
    timed: int = 0
    duration_sum_ms: int = Field(default=0, sa_type=BigInteger)
    duration_sample: list[int] = Field(default_factory=list, sa_type=JSON)


class WebArenaCallCursor(SQLModel, table=True):
    """Last audited call folded into Web Arena's traffic observations."""
    id: str = Field(primary_key=True)
    call_id: int = Field(default=0, sa_type=BigInteger)
    updated_at: NaiveUTC = Field(default_factory=_now)
    observed_since: NaiveUTC | None = None  # start of the one-time shortened observation seed


class WebArenaSeedProgress(SQLModel, table=True):
    """Saved position in the initial Web observation seed."""
    id: str = Field(primary_key=True)
    observed_since: NaiveUTC
    lagged_until: NaiveUTC
    first_id: int = Field(sa_type=BigInteger)
    highwater_id: int = Field(sa_type=BigInteger)
    endpoints: list[str] = Field(sa_type=JSON)
    last_id: int = Field(sa_type=BigInteger)
    endpoint_index: int = 0
    scanned: int = 0
    eligible_calls: int = 0
    updated_at: NaiveUTC = Field(default_factory=_now)


class WebArenaSeedDayStat(SQLModel, table=True):
    """Content-free daily buckets kept separate until the seed is complete."""
    __table_args__ = (UniqueConstraint("endpoint_id", "day", name="uq_webarenaseeddaystat_endpoint_day"),)
    id: int | None = Field(default=None, primary_key=True)
    endpoint_id: str = Field(index=True)
    day: str = Field(index=True)
    calls: int = 0
    decided: int = 0
    hits: int = 0
    timed: int = 0
    duration_sum_ms: int = Field(default=0, sa_type=BigInteger)
    duration_sample: list[int] = Field(default_factory=list, sa_type=JSON)


class ArenaEvaluation(SQLModel, table=True):
    """One immutable preference for a run's creator, including its exposure context."""
    __table_args__ = (UniqueConstraint("run_id", name="uq_arena_evaluation"),)
    id: str = Field(primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    run_id: str = Field(foreign_key="arenarun.id")
    user_id: int
    kind: str
    payload: str  # encrypted selection, exposure snapshot, reasons and optional comment
    created_at: NaiveUTC = Field(default_factory=_now)


class ArchiveRetentionCursor(SQLModel, table=True):
    """Where `application.archive_retention` has got to in `archivekey`. One row
    (`id = "archivekey"`): `after_id` is the last key id a run finished; a pass that reaches the
    end of the table starts again from 0. Written only by `application.archive_retention`."""

    id: str = Field(primary_key=True)
    after_id: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    passes: int = Field(default=0)               # completed walks over the whole table
    updated_at: NaiveUTC = Field(default_factory=_now)


class ArchiveObjectPending(SQLModel, table=True):
    """An object-stored archive body that may have lost its last snapshot (row retention deleted it,
    or an erasure left it to another key), deleted from object storage by row retention once
    `recorded_at` is older than the grace period, unless a snapshot references `content_hash`.
    Written only by `domain.governance.archive_objects`; the
    recorder locks the row of the hash it is about to name (`archive._object_may_be_gone`)."""

    __table_args__ = (Index("ix_archiveobjectpending_recorded_at", "recorded_at"),)

    content_hash: str = Field(primary_key=True)
    recorded_at: NaiveUTC = Field(default_factory=_now)
    # A delete was attempted: the object may be gone, so a recorder keeps its own copy.
    deleting: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default="false"))
    deleted_at: NaiveUTC | None = None   # the object went; the row stays one grace period
    attempts: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))


class CallObjectPending(SQLModel, table=True):
    """Work on one call's object that is still to do: a `put` that holds the frame's bytes, or a
    `delete`. Written only by `domain.governance.call_object_jobs`
    (docs/context/architecture/archive.md, "Call objects"). `org_id` has no foreign key: a delete
    outlives its team."""

    __table_args__ = (
        UniqueConstraint("org_id", "call_ref", name="uq_callobjectpending_org_id_call_ref"),
        Index("ix_callobjectpending_due_at", "due_at"),
        # SQLite gives the id of a deleted last row to the next one; a late worker would take it for its own.
        {"sqlite_autoincrement": True},
    )

    id: int | None = Field(default=None, sa_column=Column(
        BigInteger().with_variant(Integer(), "sqlite"), primary_key=True))
    org_id: int
    call_ref: str
    action: str                                   # "put" | "delete"
    body: bytes | None = None                     # the frame of a put; a delete has none
    called_at: NaiveUTC | None = None             # when the call of a put began
    version: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    due_at: NaiveUTC | None = None                # NULL: parked, no worker takes it
    again_at: NaiveUTC | None = None              # a delete is done only once one began after this
    attempts: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    failed: str | None = None                     # why it is parked
    created_at: NaiveUTC = Field(default_factory=_now)


class CallObjectCutoff(SQLModel, table=True):
    """A team whose call objects are erased up to a moment: it erased its archive, or was deleted.
    Written only by `domain.governance.call_object_cutoffs` (docs/context/architecture/archive.md,
    "Call objects"). The row stays for good, and `org_id` has no foreign key: it outlives its team."""

    org_id: int = Field(sa_column=Column(Integer, primary_key=True, autoincrement=False))
    before: NaiveUTC                              # a call that began earlier is erased
    due_at: NaiveUTC | None = None                # NULL: all that was stored is deleted
    again_at: NaiveUTC                            # done only once a pass began after this
    position: str | None = None                   # the object after which an unfinished pass goes on
    pass_began_at: NaiveUTC | None = None


class ArchiveEndpointStat(SQLModel, table=True):
    """The archive report's running totals, one row per endpoint — maintained by the recorder
    through batched per-endpoint deltas (archive.flush_stats), so the panel reads 50 tiny rows instead of walking
    434k keys + 505k snapshots (measured 9.9s + 8.0s + 14.8s per report on prod, 2026-09-03).
    Counters move only via atomic column arithmetic (col = col + n): the credit-block drift
    taught us what read-modify-write does under parallel settles."""

    endpoint_id: str = Field(primary_key=True)
    provider: str = Field(default="")
    policy: str = Field(default="forbidden")       # the policy last observed for this endpoint
    keys: int = Field(default=0)                   # distinct questions ever seen
    stable: int = Field(default=0)                 # refetches whose stripped answer matched
    changed: int = Field(default=0)                # refetches whose stripped answer differed
    snapshots: int = Field(default=0)              # versions stored (bodies + dedup references)
    bodies_kept: int = Field(default=0)            # versions whose bytes were kept
    kept_bytes: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))  # can pass int32
    newest_fetch: NaiveUTC | None = Field(default=None)


class ArenaInsightState(SQLModel, table=True):
    """The published Enrich Arena statistics (`payload`), never raw request/response content. The
    other columns are the retired collector's position."""
    id: str = Field(primary_key=True)
    cursor: int = Field(default=0, sa_type=BigInteger)
    resume_cursor: int | None = Field(default=None, sa_type=BigInteger)
    scan_until: NaiveUTC
    updated_at: NaiveUTC | None = None
    rolled_until: NaiveUTC | None = None
    payload: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))


class ArenaVerificationSnapshot(SQLModel, table=True):
    """Published aggregate only; private contact evidence never enters this table."""
    id: str = Field(primary_key=True)
    source_digest: str
    published_at: NaiveUTC = Field(index=True)
    payload: dict = Field(default_factory=dict, sa_column=Column(JSON))


class EndpointDayStat(SQLModel, table=True):
    """One catalog endpoint's observed reliability for one UTC day — the read model behind
    `domain/catalog/stats`. Folded from `callrecord` by `application.catalog_stats.refresh` (the
    `treg-worker catalog stats` cron), which is this table's only writer; the catalog reads thirty
    of these rows per endpoint instead of aggregating a month of audit rows on every refresh,
    which competed with the money path for the database's cache.

    Every column is a count, a timestamp or a bounded sample of durations: nothing here can
    identify a caller, and the floors in `stats.publish` still apply when the rows are read back.
    """

    __table_args__ = (Index("ix_endpointdaystat_day", "day"),)  # the window prune

    endpoint_id: str = Field(primary_key=True)
    day: str = Field(primary_key=True)  # YYYY-MM-DD, UTC, from CallRecord.created_at
    n: int = Field(default=0)              # rows the provider actually saw (refused_by IS NULL)
    ok: int = Field(default=0)             # 2xx
    bad: int = Field(default=0)            # 5xx, plus 405 (a stale catalog contract, see stats)
    last_ok_at: NaiveUTC | None = Field(default=None)
    hits: int = Field(default=0)
    hit_decided: int = Field(default=0)
    paid_hits: int = Field(default=0)      # per_success fallback rows, see stats.observed
    free_misses: int = Field(default=0)
    latency_seen: int = Field(default=0)   # successful rows with a duration, for the reservoir
    latency_sample: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    updated_at: NaiveUTC = Field(default_factory=_now)
    # Calls per contract verdict word (`CallRecord.verdict`), `{"valid": 31, "catch_all": 4}`.
    # NULL on a bucket folded before the column existed; read as empty.
    verdicts: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # Legacy async buckets need a full recount before their mutable terminal evidence is read.
    terminal_reconciled: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=text("false")))
    # The provider's own 429s on treg's key (`stats.refused_by_provider`), each team's hour capped,
    # and the teams behind them. Recorded only: no published number reads them.
    limited: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")))
    limited_teams: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")))


class EndpointRefusalHour(SQLModel, table=True):
    """How often a provider answered 429 to one team on treg's key, per endpoint and UTC hour: the
    working rows behind `EndpointDayStat.limited`. `application.catalog_stats.refresh` is the only
    writer and keeps about two days. Team deletion clears it with the team.
    """

    endpoint_id: str = Field(primary_key=True)
    day: str = Field(primary_key=True)  # YYYY-MM-DD, UTC, from CallRecord.created_at
    hour: int = Field(primary_key=True)
    org_id: int = Field(primary_key=True)
    n: int = Field(default=0)


class RoutedCostDay(SQLModel, table=True):
    """What one team's routed calls of one routed endpoint were charged on one UTC day: the read
    model behind `stats.routed_costs`. Folded from the `route_cost_hit` rows of `callrecord` by
    `application.catalog_stats.refresh`, its only writer, in the same pass and transaction as
    `EndpointDayStat`. It names teams so the reader can count them; nothing per team ever leaves
    the reader. Team deletion clears it with the team.
    """

    __table_args__ = (Index("ix_routedcostday_day", "day"),)  # the window prune

    endpoint_id: str = Field(primary_key=True)
    day: str = Field(primary_key=True)  # YYYY-MM-DD, UTC, from CallRecord.created_at
    org_id: int = Field(primary_key=True)
    calls: int = Field(default=0)
    hits: int = Field(default=0)
    charged_micro: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default=text("0")))


class RankingsSnapshot(SQLModel, table=True):
    """The public /rankings boards, built from `EndpointDayStat` by `application.rankings.refresh`
    (the `treg-worker rankings refresh` cron), which is this table's only writer. One row
    (`id = "current"`), replaced whole on each run; the page and `/rankings/data/*` read only it, so
    no web process adds up the day buckets. It holds counts, rates and durations per tool and
    endpoint, never a team, a key or money.
    """

    id: str = Field(primary_key=True)
    through: str = Field(default="")   # YYYY-MM-DD, the newest complete UTC day the boards cover
    body: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    built_at: NaiveUTC = Field(default_factory=_now)


class EndpointStatDirty(SQLModel, table=True):
    """An audit-corrected endpoint/day whose reliability bucket needs a recount.

    Audit marks the actual submission day in the same transaction as its terminal correction.
    The catalog worker replaces that day's folded evidence and acknowledges only the revision
    it read, so another correction during a recount remains queued. A successful full recount
    advances a retained marker's age bound to the source scan start; failures preserve its age.
    This is lossy analytics, separate from the durable task status and money transaction.

    A day is recounted in slices. `scan` is an unfinished recount: the marker's `queued_at` and
    `revision` and the time when it started, the counts so far (`tally`), the last row read (`after`,
    None once the day is read) and the highest call id it covers (`upto`). It is never published.
    """

    __table_args__ = (Index("ix_endpointstatdirty_retry_at_endpoint_id_day",
                            "retry_at", "endpoint_id", "day"),)

    endpoint_id: str = Field(primary_key=True)
    day: str = Field(primary_key=True)
    revision: int = Field(
        default=1, sa_column=Column(BigInteger, nullable=False, server_default=text("1")))
    queued_at: NaiveUTC = Field(default_factory=_now)  # oldest uncovered correction's age bound
    retry_at: NaiveUTC = Field(default_factory=_now)  # not before; also the order days are served in
    failures: int = Field(  # tries in a row that saved no slice
        default=0, sa_column=Column(Integer, nullable=False, server_default=text("0")))
    scan: dict | None = Field(default=None, sa_column=Column(JSON(none_as_null=True), nullable=True))


class EndpointStatCursor(SQLModel, table=True):
    """Where `application.catalog_stats.refresh` has got to in `callrecord`, and whether it has
    caught up. One row (`id = "callrecord"`). `caught_up_at` is NULL until a run drains the backlog,
    and the catalog publishes no observations until a recent run has caught up. Missing or stale
    worker evidence never authorizes a request-triggered audit-table aggregate.
    """

    id: str = Field(primary_key=True)
    cursor_id: int = Field(default=0, sa_type=BigInteger)  # last consumed CallRecord.id
    watermark: NaiveUTC | None = Field(default=None)  # created_at of the last consumed row
    caught_up_at: NaiveUTC | None = Field(default=None)
    updated_at: NaiveUTC = Field(default_factory=_now)


class LifecycleEmail(SQLModel, table=True):
    """One lifecycle email to one person: which flow and step, for which team, and Resend's id once
    it was accepted. Written by `application.lifecycle_email` alone; the row is claimed before the
    send, so a row without `message_id` is a send whose outcome is unknown and is never retried. Step 0 is
    no email: the person's team is in the comparison group of that flow."""

    __table_args__ = (UniqueConstraint("user_id", "flow", "step", name="uq_lifecycleemail_user_flow_step"),)

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True)
    org_id: int
    flow: str
    step: int
    created_at: NaiveUTC = Field(default_factory=_now, index=True)
    message_id: str | None = Field(default=None)


class ApiKeySpendDay(SQLModel, table=True):
    """One team's billed spend through one API key on one tool on one UTC day: the read model behind
    the Team page's "Spent" column and the Usage page's spend chart. Folded from the ledger's
    `settle` entries by `application.key_spend_rollup` (the `treg-worker spend rollup` cron), which
    is this table's only writer; team deletion clears it with the team. The pages read a few
    hundred of these rows instead of every settle entry of the window plus its audit row.

    The money is the ledger's; the audit row only names the key (`docs/context/architecture/money.md`,
    "Spend per API key"). `api_key_id = 0` is the team's one "not attributed" line for the day:
    a charge whose call has no keyed audit row. `charges` counts settle entries, not calls: a
    routed call or an overflow hold settles more than once.
    """

    org_id: int = Field(foreign_key="org.id", primary_key=True)
    day: str = Field(primary_key=True)  # YYYY-MM-DD, UTC, from LedgerEntry.created_at
    api_key_id: int = Field(primary_key=True)  # 0 = not attributed; no foreign key, a key row may go
    endpoint_id: str = Field(primary_key=True)  # LedgerEntry.endpoint_id; "" when the entry has none
    spent_micro: int = Field(default=0, sa_column=Column(BigInteger, nullable=False))
    charges: int = Field(default=0)
    updated_at: NaiveUTC = Field(default_factory=_now)


class ApiKeySpendCursor(SQLModel, table=True):
    """Where `application.key_spend_rollup` has got to in the ledger. One row (`id = "ledger"`).

    Ledger ids are random, so the position is the pair `(watermark_at, watermark_id)`: the last
    folded settle entry in `(created_at, id)` order. `history_from` is the first UTC day the rollup
    holds; nothing reads before it. `caught_up_at` is NULL until a run drains the first backfill,
    and the pages say spend history is being prepared until then. `recounted_on` is the UTC day the daily recount
    last finished; the `recount_*` columns are the lease and progress of the one in flight.
    """

    id: str = Field(primary_key=True)
    watermark_at: NaiveUTC
    watermark_id: str = Field(default="")
    history_from: str  # YYYY-MM-DD
    caught_up_at: NaiveUTC | None = Field(default=None)
    recounted_on: str | None = Field(default=None)
    # The recount in progress: its day, the last team done, and the run holding it until when.
    recount_day: str | None = Field(default=None)
    recount_after_org: int = Field(default=0)
    recount_owner: str | None = Field(default=None)
    recount_lease_until: NaiveUTC | None = Field(default=None)
    updated_at: NaiveUTC = Field(default_factory=_now)


class CallUsageDay(SQLModel, table=True):
    """How many audit rows one team wrote for one member, kind, tool and client on one UTC day, and
    when the last of them was: the read model behind the Usage page's counts and the observed-agents
    roster. Folded from `callrecord` by `application.call_usage_rollup` (the `treg-worker usage
    rollup` cron), which is this table's only writer; team deletion clears it with the team. The
    reports read a few hundred of these rows instead of every audit row of the window.

    `kind` is the audit row's own value; readers map an unexpected one to "call", as they always
    did. Counts inherit the audit table's loss: a row `audit.py` shed is not counted here either.
    """

    org_id: int = Field(foreign_key="org.id", primary_key=True)
    day: str = Field(primary_key=True)  # YYYY-MM-DD, UTC, from CallRecord.created_at
    user_email: str = Field(primary_key=True)
    kind: str = Field(primary_key=True)
    tool_name: str = Field(primary_key=True)
    client: str = Field(primary_key=True)
    calls: int = Field(default=0)
    last_at: NaiveUTC
    updated_at: NaiveUTC = Field(default_factory=_now)


class CallUsageCursor(SQLModel, table=True):
    """Where `application.call_usage_rollup` has got to in `callrecord`. One row
    (`id = "callrecord"`). `cursor_id` is the last folded `CallRecord.id`; reports add the rows
    after it live. `history_from` is the first UTC day the rollup counts; a day row from before it
    only says that a member was active then (`keep_last_seen`).
    `caught_up_at` is NULL until a run drains the first backfill, and the reports say usage is
    being prepared until then. With no row at all (the worker never ran) the reports aggregate
    `callrecord` directly, as a small self-hosted registry without the cron always has.
    """

    id: str = Field(primary_key=True)
    cursor_id: int = Field(default=0, sa_type=BigInteger)
    watermark: NaiveUTC | None = Field(default=None)  # created_at of the last folded row
    history_from: str  # YYYY-MM-DD
    caught_up_at: NaiveUTC | None = Field(default=None)
    updated_at: NaiveUTC = Field(default_factory=_now)


# Showcase leaderboard (docs/context/architecture/showcase.md).
# Teams apply their apps to the /showcase leaderboard; staff review them. treg is the only writer of
# these tables: makers through `application.showcase`, staff through its staff API (which the
# private admin calls), the weekly worker for `showcaseweek`. The public leaderboard shows only
# approved entries and, per the maker's consent, bucketed activity - never the team, an exact count
# or money.

SHOWCASE_STATUSES = "('pending', 'approved', 'rejected', 'hidden')"


class ShowcaseApp(SQLModel, table=True):
    """One app on the leaderboard. The live columns are what the public sees once approved;
    `pending` holds a proposed revision (a new application or an edit) waiting for review, with the
    same keys as the live columns. Image keys point into the media buckets: live ones are published,
    pending ones may still be in staging."""

    __table_args__ = (
        CheckConstraint(f"status IN {SHOWCASE_STATUSES}", name="ck_showcaseapp_status"),
        CheckConstraint("version >= 0", name="ck_showcaseapp_version"),
        CheckConstraint("usage_source IN ('team', 'keys')", name="ck_showcaseapp_usage_source"),
        Index("ix_showcaseapp_status_id", "status", "id"),
    )
    id: int | None = Field(default=None, primary_key=True)
    org_id: int = Field(foreign_key="org.id", index=True)
    status: str = Field(default="pending")
    name: str = Field(default="")
    url: str = Field(default="")
    tagline: str = Field(default="")
    description: str = Field(default="")
    category: str = Field(default="")
    maker_name: str = Field(default="")
    x_handle: str = Field(default="")
    launch_post_url: str = Field(default="")
    icon_key: str | None = Field(default=None)
    shot_keys: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    show_calls: bool = Field(default=False)        # call tier, Most active and Rising boards
    show_streak: bool = Field(default=False)       # active-day streak
    show_providers: bool = Field(default=False)    # providers used
    show_categories: bool = Field(default=False)   # capability mix
    # Where the app's activity comes from: all of the team's calls, or only those made with the API
    # keys in `ShowcaseAppKey`. Set by the team's owner or admin and applied at once (not reviewed).
    usage_source: str = Field(default="team")
    # none_as_null: a cleared proposal is SQL NULL, not JSON null, so "pending IS NOT NULL" means
    # "something waits for review".
    pending: dict | None = Field(default=None, sa_column=Column(JSON(none_as_null=True), nullable=True))
    reject_reason: str = Field(default="")
    submitted_by: int | None = Field(default=None, foreign_key="user.id", ondelete="SET NULL")
    version: int = Field(default=0)
    created_at: NaiveUTC = Field(default_factory=_now)
    updated_at: NaiveUTC = Field(default_factory=_now)
    approved_at: NaiveUTC | None = Field(default=None)


class ShowcaseAppEvent(SQLModel, table=True):
    """Append-only history of an app: applications, edits and review decisions."""

    __table_args__ = (
        UniqueConstraint("app_id", "version", name="uq_showcaseappevent_version"),
        CheckConstraint("version > 0", name="ck_showcaseappevent_version"),
        CheckConstraint("source IN ('web', 'api', 'admin')", name="ck_showcaseappevent_source"),
    )
    id: int | None = Field(default=None, primary_key=True)
    app_id: int = Field(foreign_key="showcaseapp.id", ondelete="CASCADE")
    version: int
    action: str             # applied | edited | approved | rejected | hidden | unhidden | withdrawn
    changes: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))  # {field: [before, after]}
    note: str = Field(default="")
    actor: str
    source: str
    created_at: NaiveUTC = Field(default_factory=_now)


class ShowcaseAppKey(SQLModel, table=True):
    """An API key whose calls are an app's activity (when its `usage_source` is "keys"). A key
    belongs to at most one app. Written only by `application.showcase`; it goes with the app, and
    team deletion removes it before the team's keys."""

    api_key_id: int = Field(primary_key=True, foreign_key="apikey.id", ondelete="CASCADE")
    app_id: int = Field(foreign_key="showcaseapp.id", ondelete="CASCADE", index=True)
    created_at: NaiveUTC = Field(default_factory=_now)


class ShowcaseWeek(SQLModel, table=True):
    """The activity of one source in one UTC week (Monday start): a team's calls (`api_key_id` 0) or
    one API key's, kept while an approved /showcase app uses that source. Written only by
    `application.showcase.refresh_activity`, which adds new calls as they arrive (the current week's
    row grows until the week ends); team deletion removes it with the team. Rows add up exactly: the
    leaderboard sums the last four complete weeks and unions their provider lists."""

    __table_args__ = (
        CheckConstraint("calls >= 0", name="ck_showcaseweek_calls"),
        CheckConstraint("active_days BETWEEN 0 AND 127", name="ck_showcaseweek_active_days"),
    )
    org_id: int = Field(primary_key=True, foreign_key="org.id", ondelete="CASCADE")
    api_key_id: int = Field(primary_key=True)  # 0 = the whole team; no foreign key, like ApiKeySpendDay
    week_start: str = Field(primary_key=True)  # YYYY-MM-DD, a Monday, UTC
    calls: int = Field(default=0)
    active_days: int = Field(default=0)  # bit d set = a call on day d of the week (0 = Monday)
    providers: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    categories: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))  # {domain: calls}
    computed_at: NaiveUTC = Field(default_factory=_now)


class ShowcaseCursor(SQLModel, table=True):
    """How far `application.showcase.refresh_activity` has counted one source's calls: the last
    `callrecord.id` folded into its week rows. Each run reads only calls after it, over the
    `(org_id, id)` index for a team or `(org_id, api_key_id, id)` for a key, so no run re-reads a
    source's history. Same writers as `ShowcaseWeek`."""

    org_id: int = Field(primary_key=True, foreign_key="org.id", ondelete="CASCADE")
    api_key_id: int = Field(primary_key=True)  # 0 = the whole team
    through_id: int = Field(default=0, sa_column=Column(BigInteger, nullable=False))
    updated_at: NaiveUTC = Field(default_factory=_now)


class ShowcaseVote(SQLModel, table=True):
    """One signed-in person's upvote on one app: the row is the vote. Written only by
    `application/showcase.py`; taking the upvote back deletes the row."""

    __table_args__ = (
        UniqueConstraint("app_id", "user_id", name="uq_showcasevote_app_user"),
        Index("ix_showcasevote_app_id", "app_id"),
    )
    id: int | None = Field(default=None, primary_key=True)
    app_id: int = Field(foreign_key="showcaseapp.id", ondelete="CASCADE")
    user_id: int = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    created_at: NaiveUTC = Field(default_factory=_now)


class TeamDatabase(SQLModel, table=True):
    __table_args__ = (
        UniqueConstraint("org_id", name="uq_teamdatabase_org"),
        UniqueConstraint("turso_database_ref", name="uq_teamdatabase_turso_ref"),
        UniqueConstraint("connection_ref", name="uq_teamdatabase_connection_ref"),
        CheckConstraint("length(trim(turso_database_ref)) > 0", name="ck_teamdatabase_turso_ref"),
        CheckConstraint("database_generation > 0", name="ck_teamdatabase_generation"),
        CheckConstraint(
            "status != 'ready' OR (connection_ref IS NOT NULL AND length(trim(connection_ref)) > 0)",
            name="ck_teamdatabase_ready_connection",
        ),
    )
    id: int | None = Field(default=None, primary_key=True)
    org_id: int
    turso_database_ref: str
    connection_ref: str | None = Field(default=None)
    status: str = Field(default="provisioning", sa_column=Column(String, nullable=False, server_default="provisioning"))
    database_generation: int = Field(default=1, sa_column=Column(Integer, nullable=False, server_default="1"))
    created_at: NaiveUTC = Field(default_factory=_now)
    updated_at: NaiveUTC = Field(default_factory=_now)


class TableDoc(SQLModel, table=True):
    __table_args__ = (
        UniqueConstraint("org_id", "name", name="uq_tabledoc_org_name"),
        UniqueConstraint("org_id", "creation_key", name="uq_tabledoc_creation_request"),
        UniqueConstraint("team_database_id", "sql_name", name="uq_tabledoc_database_sql_name"),
        CheckConstraint(
            "length(trim(id)) > 0 AND length(trim(name)) > 0 AND length(trim(sql_name)) > 0 "
            "AND length(trim(creation_key)) > 0 AND length(trim(creation_fingerprint)) > 0",
            name="ck_tabledoc_identity",
        ),
        CheckConstraint("substr(sql_name, 1, 7) != 'sqlite_'", name="ck_tabledoc_sql_name_reserved"),
        CheckConstraint(
            "sql_name GLOB '[a-z_]*' AND sql_name NOT GLOB '*[^a-z0-9_]*' "
            "AND length(CAST(sql_name AS BLOB)) = length(sql_name)",
            name="ck_tabledoc_sql_name_format",
        ).ddl_if(dialect="sqlite"),
        CheckConstraint(
            "sql_name COLLATE \"C\" ~ '^[a-z_][a-z0-9_]*$'", name="ck_tabledoc_sql_name_format",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint("schema_version IS NULL OR schema_version > 0", name="ck_tabledoc_schema_version"),
        CheckConstraint("database_generation IS NULL OR database_generation > 0", name="ck_tabledoc_generation"),
        CheckConstraint("metadata_revision > 0", name="ck_tabledoc_metadata_revision"),
        CheckConstraint("status != 'ready' OR schema_version IS NOT NULL", name="ck_tabledoc_ready_schema"),
        CheckConstraint("status != 'ready' OR database_generation IS NOT NULL", name="ck_tabledoc_ready_generation"),
    )
    id: str = Field(primary_key=True)
    org_id: int
    team_database_id: int
    name: str
    sql_name: str
    creation_key: str
    creation_fingerprint: str
    schema_version: int | None = Field(default=None)
    database_generation: int | None = Field(default=None)
    metadata_revision: int = Field(default=1, sa_column=Column(Integer, nullable=False, server_default="1"))
    status: str = Field(default="creating", sa_column=Column(String, nullable=False, server_default="creating"))
    column_metadata: list = Field(default_factory=list, sa_column=Column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"), nullable=False,
    ))
    created_by: str
    created_at: NaiveUTC = Field(default_factory=_now)
    updated_at: NaiveUTC = Field(default_factory=_now)


class ShadowCursor(SQLModel, table=True):
    """Where `application.shadow` has got to in `callrecord`. One row (`id = "callrecord"`); the
    first run starts at the newest call, so the shadow never reads history."""

    id: str = Field(primary_key=True)
    cursor_id: int = Field(default=0, sa_type=BigInteger)  # last consumed CallRecord.id
    updated_at: NaiveUTC = Field(default_factory=_now)


class ShadowPair(SQLModel, table=True):
    """One served call paired with the shadow provider's answer to the same question
    (`application.shadow`, its only writer). Holds no names, emails or phone numbers: the subject is
    a salted hash and each compared field is a yes/no. Rows past `shadow_retention_days` are deleted
    by the same job; the shadow run ends by dropping the table's rows."""

    id: int | None = Field(default=None, primary_key=True)
    created_at: NaiveUTC = Field(default_factory=_now, index=True)
    call_id: int = Field(default=0, sa_type=BigInteger)
    capability: str = Field(index=True)
    endpoint_id: str = Field(default="")          # the served provider's endpoint
    subject: str = Field(default="")              # salted hash of the normalized identity
    served_found: bool = Field(default=False)
    shadow_found: bool = Field(default=False)
    served_count: int | None = Field(default=None)
    shadow_count: int | None = Field(default=None)
    served_with_email: int | None = Field(default=None)
    shadow_with_email: int | None = Field(default=None)
    fields: dict = Field(default_factory=dict, sa_column=Column(JSON))  # {field: agreed}
    shadow_status: int = Field(default=0)         # 0 = no answer (timeout or transport error)
    shadow_ms: int | None = Field(default=None)
    shadow_units: float | None = Field(default=None)
    served_cost_micro: int = Field(default=0)


class GatewayTeam(SQLModel, table=True):
    """A team whose calls a call gateway runs (docs/context/architecture/gateway.md). Written only by
    `domain/gateway.py`. `moved_at` is null while treg waits for the team's last calls to settle."""

    org_id: int = Field(primary_key=True, sa_column_kwargs={"autoincrement": False})
    account: str = Field(unique=True)  # the team's id at the gateway, a UUID
    started_at: NaiveUTC = Field(default_factory=_now)
    moved_at: NaiveUTC | None = Field(default=None)
    opening_micro: int = Field(default=0, sa_type=BigInteger)  # the balance handed over at `moved_at`
    # The recent grant and topup entries that `opening_micro` already holds.
    counted: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))


class GatewayExport(SQLModel, table=True):
    """The version of what gateways are told, and the digest of its content. One row, id 1."""

    id: int = Field(primary_key=True, sa_column_kwargs={"autoincrement": False})
    version: int = Field(default=0, sa_type=BigInteger)
    digest: str = Field(default="")
    rules: str = Field(default="[]")  # the route rules and the table that were last read from the shared store,
    companies: str = Field(default="")  # sent on while it cannot be read
    # [account, provider] of each credential that did not open. They are tried again: the key may have been wrong.
    unopened: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
