# treg · OpenClaw Templates

One OpenClaw Template per treg demo page. Each folder stands alone, installs the treg plugin
(`@superdesigndev/treg`) at the version this repo publishes, and carries no credentials or prepaid
account. Publishing steps: [docs/OPENCLAW-PLUGIN.md](../../docs/OPENCLAW-PLUGIN.md).

## Try a Template

1. Install it from ClawHub, or from this folder with `openclaw templates add ./treg-local-business`
   and review the requested permissions. Add creates a new agent each time.
2. Under **Settings → Plugins → treg**, select **Sign in** and choose the intended team.
3. Give the agent a brief, for example: "Find plumbers in Newtown, Sydney rated 4.5 or higher with
   no website listed. Research the best match and show how you checked it." Agree on a spend limit
   before paid work. Review any outreach or publication separately.

## Edit and rebuild

`CLAW.md` holds the role that installs as `SOUL.md`. `BOOTSTRAP.md` guides first use. `skills/` holds
the end-to-end procedure; `workspace/avatars/` and `assets/icon.png` supply the avatar and listing
icon. Lead Signals and Doomscroll include optional digests that install disabled; keep them off until
schedule, delivery and budget are agreed.

Check an edit with `openclaw templates validate ./<name>` and
`openclaw templates build ./<name> --out /tmp/<name>.tgz`.

## Collection

### [Local Lead Finder](https://treg.to/local-business)

Use treg to find local businesses that match map filters and rank them with evidence from reviews, ads, social pages and nearby competitors.

[Project](treg-local-business/)

### [Lead Signals](https://treg.to/leads-signals)

Use treg to turn dated public hiring, funding, technology and discussion signals into a ranked list of newly relevant companies.

[Project](treg-leads-signals/)

### [Company API](https://treg.to/company-api)

Give treg a domain and get a sourced company brief covering the business, financing, stack, market presence, customer feedback, leadership and hiring.

[Project](treg-company-api/)

### [Follower Analysis](https://treg.to/follower-analysis)

Use treg to sample a public follower audience, summarize its roles and seniority, and show which groups have evidence of customer fit.

[Project](treg-follower-analysis/)

### [Jobs API](https://treg.to/jobs-api)

Use treg to compare live openings against a résumé, trace who owns the work, and check what employers actually offer.

[Project](treg-jobs-api/)

### [Recruiter](https://treg.to/recruit)

Use treg to source candidates from a job post, check their public work against the brief and prepare a shortlist for human review.

[Project](treg-recruit/)

### [Reviews API](https://treg.to/reviews)

Use treg to turn public reviews into counted themes, short linked excerpts, and draft product work that a reader can trace to the evidence.

[Project](treg-reviews/)

### [Doomscroll](https://treg.to/doomscroll)

Use treg to turn a topic and a time window into a short cross-platform digest of new stories, watchable clips, and linked firsthand reactions.

[Project](treg-doomscroll/)

### [Web Access](https://treg.to/web-access)

Use treg to search and read the public web, returning the source data alongside the route that actually delivered it.

[Project](treg-web-access/)

### [REA for Growth](https://treg.to/rea-growth)

Use treg to reconstruct how a company found users, then turn its best-supported distribution moves into experiments for your stage.

[Project](treg-rea-growth/)

### [REA for SEO](https://treg.to/rea-seo)

Use treg to trace a company’s Google visits and AI recommendations to the exact queries, pages and sources behind them, then build a stage-fit playbook.

[Project](treg-rea-seo/)

### [AEO](https://treg.to/aeo)

Use treg to find buyer questions, measure which products AI recommends, and draft a plan to earn a place on the pages those answers cite.

[Project](treg-aeo/)

### [Social Autopilot](https://treg.to/social)

Use treg to find breakout posts, explain their structure and audience response, and prepare two versions for an optional, separately approved posting test.

[Project](treg-social/)
