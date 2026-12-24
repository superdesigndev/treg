"""endpointdaystat: drop the hit evidence that recorded only misses

Revision ID: 0169
Revises: 0168
Create Date: 2026-12-24

A tool whose miss is an error status, with no verified adapter and no reported charge, had a `hit`
recorded on its misses only, so its day buckets hold misses and no finds and publish a hit rate
near 0%. The fold now reads those tools by `results.hit_source`; this clears what it stored before,
and the rate builds up again from the days folded since. `n`, `ok`, `bad` and latency stay.

The list is the tools `hit_source` does not read by adapter, under every id their calls were
stored by, plus two Data Legion Base tools that had the same buckets until they got an adapter.
`datalegion.people.enrich` and `datalegion.companies.enrich` are left out: an adapter judged every
call stored under those names.

Lock and expected duration (PostgreSQL): one row lock on the fold's cursor, which its writer holds
for each batch, so no bucket read before this is written back after it; then at most one window of
day rows for the listed tools, by primary key.

Data only; downgrade cannot restore the counts and leaves them.

Rollback floor: none. An older release reads the same columns and only counts one-sided again.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0169"
down_revision: str | Sequence[str] | None = "0168"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

contract = True  # pro forma, see the rollback floor note: the operation rewrites data


def upgrade() -> None:
    op.execute("UPDATE endpointstatcursor SET updated_at = updated_at")
    op.execute("""
UPDATE endpointdaystat SET hits = 0, hit_decided = 0
WHERE hit_decided > 0 AND endpoint_id IN (
    'akta.companies.brand.assets',
    'atly.places.detail',
    'contactout-hashed.people.audience.email-hash',
    'contactout.people.audience.email-hash',
    'corpoapi.companies.filings',
    'corpoapi.companies.financials',
    'corpoapi.companies.officers',
    'corpoapi.companies.owners',
    'corpoapi.companies.ownership.graph',
    'corpoapi.companies.registry.profile',
    'datalegion.companies.enrich.base',
    'datalegion.companies.enrich.premium',
    'datalegion.people.email.find',
    'datalegion.people.enrich.base',
    'datalegion.people.enrich.base-contact',
    'datalegion.people.enrich.premium-contact',
    'datalegion.people.enrich.premium-no-contact',
    'datalegion.people.phone.find',
    'fetchinio.linkedin.post.engagement',
    'fetchinio.linkedin.user.reactions',
    'firmable.companies.tech_stack',
    'forager.companies.tech_stack',
    'forager.people.profile.from_phone',
    'fundable.companies.get',
    'fundable.deals.get',
    'fundable.deals.investors',
    'fundable.investors.get',
    'fundable.people.get',
    'getxapi.x.post.detail',
    'greenhouse.companies.jobs.departments',
    'greenhouse.companies.jobs.detail',
    'greenhouse.companies.jobs.offices',
    'jobspipe.companies.technologies',
    'leadocean.companies.people',
    'leadocean.people.reverse',
    'lever.eu.postings.get',
    'lever.postings.get',
    'smartrecruiters.company.posting',
    'upspring.ads.advertiser.compare',
    'upspring.ads.advertiser.detail',
    'upspring.ads.advertiser.request',
    'upspring.ads.advertiser.similar',
    'upspring.ads.detail',
    'upspring.ads.landing_page.detail',
    'upspring.ads.landing_page.list.by_advertiser',
    'upspring.ads.similar',
    'upspring.ads.taxonomy.categories',
    'village.companies.enrich.stored',
    'village.companies.intro_paths',
    'village.people.enrich',
    'village.people.enrich.stored',
    'village.people.from_email',
    'village.people.from_email.stored',
    'village.people.intro_paths',
    'village.people.posts',
    'virloai.instagram.hashtag.posts',
    'virloai.instagram.post.comments',
    'virloai.instagram.user.reels',
    'virloai.tiktok.hashtag.videos',
    'virloai.tiktok.user.videos',
    'virloai.tiktok.video.captions',
    'virloai.tiktok.video.comments',
    'virloai.youtube.channel.shorts',
    'virloai.youtube.hashtag.videos',
    'virloai.youtube.video.captions',
    'virloai.youtube.video.comments'
)""")


def downgrade() -> None:
    pass
