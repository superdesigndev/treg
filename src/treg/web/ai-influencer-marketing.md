# The influencer marketing playbook (2026), with Claude Code

Nine steps for a founder or marketer at a small consumer brand, with a few thousand dollars to spend and no influencer platform subscription. Each step is a prompt to type, what comes back, what to check and what to do next. All nine were run in order in Claude Code on 21 Dec 2026, one product, one session: 1,467 accounts found, 293 creators vetted, 20 audience reports, 12 creators with a contact they publish themselves, 23.1 minutes of agent time. The run was charged $9.16 on treg.to; a reader starting clean pays about $11.43, because five of our audience reports were already paid for. You still open each profile and watch each video before you write, and the agent sends nothing. The page: {BASE}/ai-influencer-marketing

## How do I find influencers for my brand with AI?

Describe your product and your buyer in a short file, then have a coding agent such as Claude Code search for the videos your buyer watches and collect the people who posted them. Through a data tool such as treg.to the agent looks up each account's followers and country, reads each person's last 12 videos for median views, reads the comments, buys an audience report for the few still in, finds the contact each creator publishes, prices an offer and drafts a first message. In our run on 21 Dec 2026, nine prompts found 1,467 accounts and ended with 12 creators we could write to, in about 25 minutes of agent time, for $9.16 as charged, or about $11.43 for a reader starting clean. The agent sends nothing. You open each profile and watch each video before you write.

## One run: from 1,467 accounts to 12 you can write to

Every number on this page is from one run on 21 Dec 2026, for one product and one buyer, on Instagram and TikTok. The brand in it, Tidewell, a zero-sugar electrolyte drink mix, is made up. The creators the run found are real, so none is shown.

- Accounts found, 25 searches: 1,467
- US individuals in the follower range, vetted: 293
- Inside the views range, no flag: 54
- Audience reports bought: 20
- Passed every check: 14
- With a contact they publish: 12

Both passes, 21 Dec 2026. The ranges were 5,000 to 50,000 followers and 5,000 to 20,000 median views. About 1 in 24 of the creators vetted ended with a contact.

### What this page does not promise

1. **Ten every time.** This is one run that reached 12. Earlier runs of the method ended at 5, 3, 3 and 6.
2. **Ten from the first pass.** The first pass alone gave 5 here and 4 in the run before. The extra round in step 9 is part of the method, not a rescue.
3. **Replies, views or sales.** Nobody was contacted. The page ends at a draft you have not sent.
4. **That the creators are what the data says.** In the run nobody opened a profile or watched a video. That part is yours.
5. **That these figures hold for another product or another month.** One buyer, one day.

## Where to start (symptoms and steps)

- You do not know whether to pay a fee, send free product or offer commission. Go to step 1
- You search for creators and get brands, clubs and coaches selling a course. Go to steps 2, 3
- A creator has the followers. You cannot tell what one of their videos gets. Go to step 4
- You are afraid of paying for followers or comments that are not real. Go to steps 4, 5
- The views look fine, but the audience may be the wrong country or the wrong age. Go to step 5
- You cannot find an email address, only a message button. Go to step 6
- You do not know what to offer, and every rate card says something else. Go to step 7
- Your first message reads like a template, and few people answer. Go to step 8
- You wanted ten creators and ended with five. Go to step 9

## How do I start influencer marketing with Claude Code?

Step 0 · Start · Setup

You need a product, Claude Code and ten minutes. No code, and no influencer platform. Every step after this one is a prompt you type; it ends in a file, and the next step reads that file.

1. **Install Claude Code** and open it in an empty folder. Use one folder per product.
2. **Set up treg.to.** Paste the line below into Claude Code and follow it. A new verified account gets $1.00 of credit, once. The run on this page was charged $9.16, so add credit before step 3: that step alone costs a little over $1.
3. **Save five lines about your product** as `product.md`: what it is, who buys it, the price and what it costs you, your budget for the first month, and your goal.

Paste into Claude Code:

```
set up treg - https://treg.to/llms.txt
```

Example · product.md:

```
What: Tidewell, a zero-sugar electrolyte drink mix in single sticks
Who buys it: runners and gym-goers aged 25 to 40 in the US who train three or more times a week
Price: $29 for 30 sticks. It costs me $9 to make and ship.
Budget: $3,000 for the first month of creator work
Goal: ten creators posting about it
```

The creators our run found are real people, so none of them is shown. They appear as Creator A, B and C with rounded numbers, and every row, address and message in an example on this page is invented.

Three things hold for every step. The agent tells you the price before a paid step and waits for your yes. It reads public pages and data through treg.to and logs into nothing. And it sends nothing: every message on this page is a draft in a file.

Under some steps you will find a line marked **say this next**. Those are the wording changes we would make after the run. They were not run, so the prompts above them are printed exactly as tested.

**Next.** Type the prompt in step 1.

## Should I pay creators, send free product or pay commission?

Step 1 · Model · Run 21 Dec · $0

Symptom: Everyone gives a different answer: gift it, pay a flat fee, pay per sale. You pick one because a thread said so.

**You have.** `product.md` from the start page.

Type this:

```
Read product.md. Compare four ways to work with creators for this product: paid sponsorship,
a UGC program, gifting, and commission. For each say what I pay, what I get, and what can go
wrong. Recommend one for my budget and say what would change your mind. Label every figure
that is not in product.md as a guess. Save model.md.
```

**You get.** `model.md`: the four ways side by side, each with what you pay, what you get and what can go wrong, then one recommendation for your budget and what would change it. Ours recommended a flat fee per video plus a commission code, with every figure that was not in `product.md` labelled as a guess. It was written with the brief in step 2 in under half a minute, with no treg.to charge.

The shape of model.md · a made-up example, shortened:

```
Paid sponsorship. I pay: a flat fee per video (guess). I get: a video on the creator's own account, on a date we agree. Can go wrong: one video flops and the fee is gone.
Gifting. I pay: a box each, no fee. I get: honest posts, when they come. Can go wrong: no promise of a post or a date.

Recommendation: a flat fee priced on their usual views, plus a code.
What would change my mind: if few of the first ten answer, switch to gifting and pay only those who offer to post.
```

**Check.**

1. Every figure that is not in `product.md` is labelled a guess. The fee levels in ours were the agent's guesses, not market prices. Treat them that way.
2. The recommendation matches your goal. Ours asked for ten creators posting, and only a paid sponsorship buys a post on a date. A UGC program gives you videos to run yourself and nothing on the creator's account.
3. "What would change your mind" is there, and you agree with it. It is the part you will want in a month.
4. If a creator posts for a fee or for free product, the post needs a disclosure. Read the rules before you agree anything.

**Next.** Step 2 turns this choice into a search brief.

treg does: Nothing in this step. Claude Code works from your five lines.

You decide: Which of the four ways you are buying. Every later step follows from it.

Go deeper: [AI UGC videos]({BASE}/ugc), [The AI ads playbook]({BASE}/ai-ads)

## How do I write a brief for finding creators?

Step 2 · Search brief · Run 21 Dec · $0

Symptom: You type your product into the search box and get competitors, shops and adverts.

**You have.** `product.md` and `model.md`.

Type this:

```
Read product.md and model.md. Write brief.md, one page: which country, fifteen searches a
person would type to find videos my buyer watches (their sport, their routine, their problem;
not my product and not a brand), a follower range, the size I want as a range of views per
video, what I would ask the creator to do, and what rules a creator out, including a
competing sponsor. Where you are guessing, say so.
```

**You get.** `brief.md`, one page: the country, fifteen searches, a follower range, a range of views per video, what you would ask the creator to do, and what rules a creator out. Ours had 15 searches (9 about running, 4 about the gym, 2 about both), 5,000 to 50,000 followers, 5,000 to 20,000 median views and 9 rule-outs. No treg.to charge.

The shape of brief.md · five of our fifteen searches, and the two ranges:

```
Searches (what the buyer would type to find videos they watch):
- half marathon training week
- cramping during long runs
- morning run routine before work
- 5am gym morning routine
- hybrid training running and lifting

Follower range: 5,000 to 50,000 (guess)
Size I want: 5,000 to 20,000 views per video, as the median of recent videos (guess)
```

**Check.**

1. The searches are what your buyer watches: their sport, their routine, their problem. None names your product or a brand. This is the choice that decides who you find. See what we learned.
2. The two ranges. They are guesses, and they decide the size of the list. In our run 188 of 293 creators vetted had a median under 5,000 views, so most accounts inside the follower range fell below the views range.
3. The rule-outs. A competing sponsor should be there. Add what you would not put your name beside.
4. The buyer's age. Step 5 rules creators out on "the buyer's age in brief.md", and this prompt does not ask for it. Ours had it only because the agent opened the brief with a line about the buyer.

If `brief.md` does not state the buyer's age:

Say this next (our suggestion, not run):

```
Start brief.md with one line on who the buyer is, with their age range.
```

**Next.** Step 3 runs these searches. It is the first step that costs money.

treg does: Nothing in this step.

You decide: The searches, the two ranges and the rule-outs.

## How do I find micro influencers for my brand?

Step 3 · Find · Run 21 Dec · $1.16

Symptom: A search for creators returns brands, clubs and people who are sponsored already.

**You have.** `brief.md`.

Type this:

```
Using treg, find creators for brief.md on Instagram and TikTok by searching for videos, not
for profiles: run each search in the brief on both platforms, two pages each, and collect
the people who posted the videos. Tell me the price before you spend more than $1 in total,
and wait for my yes. For each person look up followers and, from their own profile page,
their country. Save creators.csv with: handle, name shown, platform, link, followers, bio,
country, the id the platform uses for the account, the search that found them and how many
of the videos found were theirs. Leave out anyone outside the brief's follower range or
country, anything that is a brand, club, shop or media account, and duplicates. Tell me how
many you found and kept on each platform.
```

**You get.** `creators.csv`: one row per person, with followers, bio, country and the search that found them. Ours ran 15 searches on 2 platforms, 2 pages each: 1,163 videos, 926 accounts that posted them (483 on Instagram, 443 on TikTok). 333 were inside the follower range, 189 of those were in the US, and 178 were kept as real individuals: 75 on Instagram and 103 on TikTok. It took 5.7 minutes and $1.16.

- Accounts that posted the videos: 926
- Inside 5,000 to 50,000 followers: 333
- In the US, by the profile lookup: 189
- Brand, club, shop or media: 11
- Kept in creators.csv: 178

First search, 21 Dec 2026. Of the 593 outside the follower range, 320 were smaller and 273 larger. In the US: 83 of 192 Instagram accounts that answered (43%) and 106 of 138 on TikTok (77%).

The shape of creators.csv · invented rows, no real creator:

```
handle,name shown,platform,link,followers,bio,country,account id,search that found them,videos found
[Creator A],[first name],instagram,[link],42000,"Marathons, training weeks, coffee",US,[id],half marathon training week,2
[Creator B],[first name],tiktok,[link],17000,"5am gym, then work",US,[id],5am gym morning routine,1
```

**Check.**

1. The count per search, and what was removed. The prompt asks for totals per platform. The file records the search that found each person, so ask for the count per search too, and for the list of accounts removed as a brand, club, shop or media account. Ours removed 11 of 189 (6%): run clubs, a coaching company, a studio, an app, clip pages and one competing drink brand's own account. They were judged by eye from the name and bio. Read the list.
2. Country comes from a profile lookup, and it can be missing. Ours returned a country for 330 of 333 accounts. The 3 with no answer were left out, and so was everyone outside the US: more than half of the Instagram accounts.
3. The price. This step costs more than $1 every time, so the agent will stop and quote. Ours would have quoted about $1.10: searches $0.09, a follower lookup for each Instagram account found $0.45, country lookups $0.52, TikTok bios $0.10. The charge was $1.16.
4. Two pages for every search. One provider's TikTok video search returns a single page. Our agent asked for one that pages. Ask the agent whether every search returned two pages on both platforms.
5. The bio column on TikTok. The TikTok search answer carried no bio, and the prompt asks for one. Our agent fetched bios for the 106 accounts it was keeping, for $0.10. Another agent may leave the column blank.
6. One person, two rows. 8 people were on both platforms. Ours kept both rows and marked them.
7. Off-topic accounts are still in the file. This prompt does not rule anyone out on topic. Step 4 flags them.

If the bio column is empty, or the same person appears twice without a mark:

Say this next (our suggestion, not run):

```
If the search gives no bio, fetch it for the ones you keep. The same person on both platforms is two rows; mark them.
```

**Next.** Step 4 reads the last 12 videos of everyone in this file.

treg does: Searches Instagram and TikTok for videos, and looks up an account's followers, bio and country. Priced per call.

You decide: Which accounts are a person and which are a business.

Go deeper: [The influencer finder workflow]({BASE}/workflows/discover-creators-in-a-niche), [Claude for social media]({BASE}/social), [Pricing]({BASE}/pricing)

## How do I check a creator's real views?

Step 4 · Vet · Run 21 Dec · $0.24

Symptom: The follower count is the only number you have, and it says little about what a video gets.

**You have.** `creators.csv` and `brief.md`.

Type this:

```
Using treg, read, for every creator in creators.csv (tell me the price first if it is over $1),
each one's last 12 videos (on Instagram, reels only). Leave out any video that belongs to
another account, and any of the first three that is older than the ones below it (pinned);
say how many you left out. For each creator give: median views, the highest video, the date
of the newest one, videos in the last 30 days, whether their captions are about the buyer's
sport or routine, and any paid partnership with which brand, saying whether it is the
platform's label or just words in the caption. Keep the links to the two newest videos.
Save vetted.csv sorted by median views. Flag anyone with no video in 30 days, anyone with fewer than 6 videos to measure, and anyone
whose captions are not about the buyer. If someone's highest video is more than ten times
their median, do not flag it: add a note, because the offer should be priced on the median.
If videos come back without a caption or a date, say so and use a source that gives them. Do not invent a score. Show the
numbers. Then tell me how many are inside the views range in brief.md with no flag.
```

**You get.** `vetted.csv`, sorted by median views: for each creator the median, the highest video, the date of the newest, videos in the last 30 days, whether the captions are about your buyer, any paid partnership, the links to the two newest videos, and the flags. Ours vetted all 178 creators in 1.8 minutes for $0.24, from 2,136 videos. 46 had a median inside the views range, and 37 of those had no flag.

|  | Instagram | TikTok | All |
|---|---|---|---|
| Creators vetted | 75 | 103 | 178 |
| Videos read | 900 | 1,236 | 2,136 |
| Left out: another account's video | 25 | 0 | 25 |
| Left out: pinned | 88 | 0 | 88 |
| Median inside 5,000 to 20,000 views | 30 | 16 | 46 |
| Inside the range, no flag | 24 | 13 | 37 |

First pass, 21 Dec 2026. 112 of the 178 had a median under 5,000 views (30 Instagram, 82 TikTok) and 20 were above 20,000. Flagged: 62. Captions not about the buyer 50, no video in 30 days 13, fewer than 6 videos to measure 1.

The shape of vetted.csv · invented rows, no real creator:

```
handle,platform,followers,videos measured,median views,highest views,newest video,videos last 30 days,captions about buyer,paid partnership,flags,note
[Creator B],instagram,17000,12,14900,22000,2026-12-19,12,yes (11 of 12),none,,
[Creator G],tiktok,23000,12,14200,780000,2026-12-20,9,yes (8 of 12),none,,highest video is 55 times the median: price on the median
[Creator W],tiktok,31000,12,2100,9000,2026-10-02,0,no (2 of 12),none,no video in 30 days; captions not about the buyer,
```

**Check.**

1. Pinned videos and other accounts' videos are left out of the median. Ours left out 88 pinned videos on 37 creators and 25 videos that belonged to another account on 14 creators, all on Instagram. The TikTok data carries no pinned mark, so nothing was left out there and we could not check it.
2. Captions and dates are there. One provider's list of reels comes back without captions or dates. The prompt tells the agent to say so and use a source that gives them. Look at the caption and date columns before you trust a flag.
3. "Captions about the buyer" is a count of words. Ours said yes when half or more of the captions mentioned running, gym or training. It let through a youth soccer coach and a diary about losing a job. Step 5 caught them. Read the column, do not rely on it.
4. One very large video is a note, not a flag. 67 of our 178 creators had a video more than ten times their median, and 16 of the 37 qualifiers carry that note. The offer is priced on the median, and the estimate deserves less trust.
5. "Videos in the last 30 days" stops at 12, because only 12 videos are read. 18 of our 37 qualifiers had 12 of 12. It matters in step 5.
6. The paid partnership label exists only in the Instagram data: 11 creators carried the platform's label, 28 had only words in a caption. On TikTok the agent can go by caption words alone.
7. Nobody watched a video. These are counts from data. You watch the two newest videos of anyone you write to.

**Next.** Step 5 reads comments, then buys the audience report. It is the expensive step.

treg does: Returns an account's recent videos with views, dates and captions. $0.002 a creator on Instagram and $0.00087 on TikTok in our run.

You decide: Whether a creator the keyword test passed is really about your buyer.

## How do I check a creator's comments and audience before I pay?

Step 5 · Comments and audience · Run 21 Dec · $3.21

Symptom: The views are real enough, but you cannot see who is watching: which country, what age, or whether the comments are people.

**You have.** `vetted.csv` and `brief.md`.

Type this:

```
Using treg, take the creators in vetted.csv whose median views are inside the range in
brief.md and who have no flag; if there are more than 20, take the 20 with the most videos in
the last 30 days. If there are fewer, say so and do not fill the gap. Their country is already in creators.csv.
Read the comments on their two newest posts. For each creator say whether the comments are
about the content or generic (emoji only, "nice", the same line repeated; if the post itself asks people
to comment a word, leave those out, say how many, and read the next newest post instead).
Save three comments per post in comments.md: one short, one middling, one long, none by the
creator. Decide from the comments and captions who you would rule out, and tell me. Then the audience
report, only for the ones still in: it costs money, so tell me the price and wait for my yes. From it add
the creator's own country, the top audience country and its share, and the top age band.
Rule out anyone whose top age band is outside the buyer's age in brief.md, and say so.
Save shortlist.md: up to ten to contact with one line each on why, and the rest with one
line each on why not. Do not pad the list to ten. For each creator list the two posts you
read, with links, and their first name if the profile gives one.
```

**You get.** `comments.md`, with three comments from each of two posts per creator, and `shortlist.md`: who to contact and why, and everyone else with the reason they are out. Ours had 37 qualifiers and read the 20 the prompt allows. 9 were ruled out on comments and captions before any report. 11 audience reports were bought. 4 creators were ruled out on audience age. 7 were left to contact, all on Instagram. It took 2.2 minutes and $3.21, or $5.03 for a reader starting clean.

- Inside the views range, no flag: 37
- Read for comments (the cap of 20): 20
- Ruled out on comments or captions: 9
- Audience report bought: 11
- Ruled out on audience age: 4
- To contact: 7

First pass, 21 Dec 2026. The 9: content not about the buyer 3, generic comments 3, a competing sponsor 1, under 18 by the bio 1, the same person as another creator on the list 1. All 11 reports showed a creator in the US with the US as the top audience country.

The shape of one shortlist.md entry · invented, no real creator:

```
Creator B (Instagram), [first name]. To contact.
Why: gym and morning routine videos; median 14,900 views with the highest only 1.5 times that; comments ask about the routine.
Audience report: creator in the US. Top audience country US, 80%. Top age band 25 to 34, 50%.
Posts read: [link], [link]

Creator O (TikTok). Not to contact.
Why not: first-marathon videos with engaged comments, but half the audience is aged 18 to 24.
```

**Check.**

1. The cap of 20 limits which comments are read. Ours had 37 qualifiers. The prompt takes the 20 with the most videos in the last 30 days, and that favours daily posters: 11 of the 20 places went to TikTok accounts, none of which survived, and 15 Instagram qualifiers were never read. Reading comments costs cents. Ask for the ones that were not read.
2. The agent judged on comments and captions. Read the bio yourself for a competing sponsor. In our extra round one creator's bio named a hydration drink among their sponsors. The agent bought the report, $0.455, and saw the sponsor only at the contact step.
3. The age rule uses only the top band. The report's bands are 13 to 17, 18 to 24, 25 to 34, 35 to 44, 45 to 64 and 65 and over, and our buyer is 25 to 40, so the agent counted 25 to 34 and 35 to 44 as inside. One creator was out with a top band of 18 to 24 at 43% against 33%. Another stayed in at 48% against 40%. Look at the shares, not only the verdict.
4. US share varies widely among those that pass. The rule tests only the top country. Across the run the 20 reports showed a US share of 35% to 97%, and 3 of the 14 creators that passed everything were under 60%.
5. Thin comments. 14 of our 40 posts returned 2 comments or fewer. Two creators went forward on captions and the report alone. The prompt has no rule for it.
6. The report is a data provider's estimate, made from outside the account. For 4 of our 20 reports the creator's city disagreed with the city in the bio; the country agreed for all 20. Before you pay a creator, ask them for a screenshot of their own analytics.
7. The price of the reports. The agent quotes it and waits. Ours were listed at $0.56 and charged $0.455 each. 4 of the 11 were charged $0, because the same account had bought them before.

If more than 20 qualified:

Say this next (our suggestion, not run):

```
Read the comments for everyone in vetted.csv who qualified and was not read. If more than 20 are still in afterwards, buy the report for the 20 with the highest median views and tell me who is left over.
```

When the agent stops to quote the price of the reports, before your yes:

Say this next (our suggestion, not run):

```
Before any audience report, decide from the comments, the captions and the bio (a competing sponsor may be named there) who you would rule out.
```

If the comments are thin:

Say this next (our suggestion, not run):

```
If a post has fewer than five comments, read the next newest instead.
```

To see how close each verdict was:

Say this next (our suggestion, not run):

```
Say which age bands you counted as the buyer's, and give each creator's share in those bands and in the US.
```

**Next.** Step 6 looks for a contact for the creators marked to contact.

treg does: Reads the comments on a post, for well under a cent, and buys an audience report for one creator: their country, the audience's top countries and its age bands. About $0.46 each in our run.

You decide: Who is ruled out. The agent proposes and gives a reason. You can overrule every line.

Go deeper: [Claude for social media]({BASE}/social), [Follower analysis for X accounts]({BASE}/follower-analysis), [Pricing]({BASE}/pricing)

## How do I find a creator's email?

Step 6 · Contacts · Run 21 Dec · $0.02

Symptom: Small creators are hard to reach by email. Some take collaborations only through a form or a message.

**You have.** `shortlist.md`.

Type this:

```
Using treg, find a public business contact for the creators to contact in shortlist.md: the
email on their profile or channel, or their manager's. If the bio has a link page, read
that page too. Only what they publish themselves.
Tell me the price before you start; some platforms cost more. Add each address to
shortlist.md and say where it is published (bio, profile email button, channel page, their
own website). Mark any you could not find. If a tool gives an address but not where
it is published, do not add it; tell me. Do not guess addresses.
```

**You get.** `shortlist.md` again, now with an address for each creator and where it is published, or a mark where none was found. In our first pass 5 of 7 had one. Over the whole run 12 of the 14 creators that passed every check had one: 8 in the bio text, 3 behind the profile's Email button and 1 on the link page in the bio. It cost $0.03 over the run for the lookups and the pages together.

The shape of the contact lines · invented, the address is an example:

```
Creator A. hello@example.com. Published: in the bio text. Note: the address belongs to a talent agency.
Creator D. hello@example.com. Published: behind the profile's Email button. Not in the bio.
Creator M. Not found. The bio link is a coaching sign-up form with no address on it.
```

**Check.**

1. Open each profile and confirm the address shows today. We opened none. "Published" on this page rests on what the tools returned.
2. An address behind the Email button can only be confirmed in the app. It does not show in a browser. 3 of our 12 rest on it.
3. Some addresses are an agency's or a manager's. 4 of our 12. Writing to one means a quote, often above the rates in step 7.
4. A link in the bio is not always a link page. In our first pass 8 pages were fetched: 4 were link pages, 2 were the creator's own site and 2 were forms. The agent should fill in no form. Across the run one address existed only on a link page, and twice a page showed a second address.
5. Not every address is for you. One creator's site showed only a customer support address. Ours did not add it.
6. No guessed addresses. The prompt forbids them, and forbids an address with no stated source. Ours had a source for every one.
7. 2 of our 14 published nothing. Both were coaches whose bio link is a coaching sign-up. For them the route is a message in the app, sent by you.

If a link turned out to be a form, or two addresses came back:

Say this next (our suggestion, not run):

```
If the bio has a link, read that page for an email address; do not fill in any form. If the bio and the page give different addresses, give both and say which is for business. Say which addresses are an agency's.
```

**Next.** Step 7 works out what to offer.

treg does: Returns the contact a profile publishes and reads the link page in a bio. A fraction of a cent each in our run.

You decide: Whether to write to an agency, and whether to write at all.

## How much should I offer a creator?

Step 7 · Price · Run 21 Dec · $0

Symptom: You have no reference for a price. The creator names one and you cannot tell whether it is fair for what a video of theirs gets.

**You have.** `shortlist.md`, `vetted.csv` and `product.md`.

Type this:

```
For each creator to contact in shortlist.md, work out an offer. Expected views are the
median views in vetted.csv; say how far to trust each one. Show the fee at $10, $20 and $30
per thousand expected views. Add up all of them at each rate and compare with my budget in
product.md. If they do not fit, say which creators fit and at what rate. Flag any
fee under $150, and say how many more creators the leftover budget would pay for. Then the break-even:
with my price and cost in product.md, how many sales the whole plan must bring to pay for
itself. Save offers.md. Label every guess as a guess.
```

**You get.** `offers.md`: for each creator the expected views, how far to trust them, and the fee at $10, $20 and $30 per thousand expected views; the totals against your budget; and the break-even. The three rates are the example's, not market prices. For our final ten, with 122,104 expected views between them, the totals were $1,221, $2,443 and $3,663. They fit the $3,000 budget at $10 and at $20. At $30 they were $663 over, and 8 of the 10 fitted for $2,762. No treg.to charge.

| The ten to contact | At $10 | At $20 | At $30 |
|---|---|---|---|
| Total for ten | $1,221 | $2,443 | $3,663 |
| Against $3,000 | fits, $1,779 left | fits, $557 left | $663 over |
| Lowest and highest fee | $52 to $151 | $103 to $302 | $155 to $453 |
| Sales to break even | 66 | 127 | 188 |

21 Dec 2026, after the extra round in step 9. Rates are per thousand expected views, and expected views are each creator's median: 5,161 to 15,100 for these ten. The ten fit at any rate up to $24.57. Break-even counts a $9 box sent to each creator and the $20 left on each sale in the example.

The shape of offers.md · invented rows from rounded numbers:

```
Creator A. Expected views 14,400 (median of 12 videos). Trust: good. Fee: $144, $288, $432.
Creator D. Expected views 5,200. Trust: medium. Fee: $52, $104, $156. Under $150 at $10 and at $20.
Creator G. Expected views 14,200. Trust: low, one video is 55 times the median. Fee: $142, $284, $426.
```

**Check.**

1. Fees are priced on median views, never on the best video. Ours marked the trust in the median as good for 3 of the ten, medium for 3 and low for 4. All four low ones had one video more than ten times their median.
2. The three rates are an example. They are not what a creator will accept. A creator can quote more, and the four with an agency's or manager's address may quote above $30.
3. Read the totals against the budget yourself. Ours fit at $10 and $20 and not at $30. In our own run the file first said all ten fit at every rate, a sentence carried over from an earlier run, and it was false at $30.
4. Small fees. At $10, 9 of our 10 fees were under $150. A creator may not answer an offer that small. At $20, one was.
5. The break-even is arithmetic, not a forecast. It says how many sales would pay for the plan. It does not say a video will bring them.
6. The leftover. Ours said the money left would pay for 14 more creators at $10 and 2 more at $20. That assumes the same average size, and the file labels it a guess.

**Next.** Step 8 drafts the first message. It carries no rate.

treg does: Nothing in this step. The agent works from the files.

You decide: The rate you open with, and where you stop.

## How do I write an influencer outreach message?

Step 8 · Outreach drafts · Run 21 Dec · $0

Symptom: You send the same message to everyone, it reads that way, and few people answer.

**You have.** `shortlist.md` and `comments.md`.

Type this:

```
Draft a first message to each creator to contact in shortlist.md. Under 90 words each. One
line about a specific recent post of theirs, using only what its caption or title and its
comments say; do not describe what happens in the video. What I sell, what I am asking for,
and one question. No rates. Mark each line I must check by watching the post. Save
outreach.md. Send nothing.
```

**You get.** `outreach.md`: one draft per creator, under 90 words, with a line about a recent post of theirs, what you sell, what you are asking for and one question. No rates. Ours had 7 drafts after the first pass and 10 after step 9, each 79 to 88 words, with 15 lines marked for you to check and a note on the source of each. No treg.to charge. Nothing was sent.

The shape of one draft · invented, no real creator or post:

```
To: Creator B (hello@example.com)

Hi [first name],

Your post about fitting a 5am session in before work had people in the comments asking for the full routine. [CHECK: watch the post; this line is from its caption and comments only]

I run Tidewell, a zero-sugar electrolyte drink mix in single sticks. I would like to send you a box and, if you like it, pay you for one short video on your account showing it in a real training day.

Would that be something you take on?

[your name]
```

**Check.**

1. Watch each post before you send. The agent wrote the line about the post from its caption and comments. It did not see the video. Every such line is marked.
2. Drafts are sent by you. The agent sends nothing and logs into nothing. Send from your own address or account, one at a time.
3. A draft is not proof of an address. In our first pass two of the 7 drafts were for creators with no address.
4. Where a post had 0 to 2 comments, the line leans on the caption alone. Read those twice.
5. No rate in the first message. The prompt forbids it. Practitioners disagree on this, as Appendix D says.
6. The disclosure. A paid post, or a post about a free product, has to say so. Agree it in writing before the video is made. Appendix C quotes the rule.

**Next.** Count the creators with a contact. If there are fewer than ten, go to step 9.

treg does: Nothing in this step.

You decide: Every word that goes out under your name.

## What do I do when the list comes back short?

Step 9 · Back to ten · Run 21 Dec · $4.53

Symptom: You wanted ten creators. The first pass leaves you with five.

**You have.** Every file so far, and a count under ten.

Type this:

```
Count the creators in shortlist.md that have a published contact. If there are fewer than
ten, write ten new searches that are different from the ones in brief.md, search again as in
the first search, and take only the new creators through the same vetting, comments,
audience report and contact steps. Add them to the same files, and redo the offers and
drafts for anyone added. Tell me the price first. Stop after one extra round and tell me the
final count.
```

**You get.** The same files, longer: new rows in `creators.csv` and `vetted.csv`, new entries in `shortlist.md` and `comments.md`, and `offers.md` and `outreach.md` redone. Ours had 5 creators with a contact, so the round ran. Ten new searches found 541 new accounts. 115 were vetted, 17 qualified, 9 got an audience report and 7 were added, all 7 with a contact they publish. It took 9.8 minutes and $4.53, or $4.99 starting clean. The run ended with 12 creators with a contact, 10 on Instagram and 2 on TikTok, from 14 that passed every check.

| The extra round | Instagram | TikTok | All |
|---|---|---|---|
| New accounts found | 286 | 255 | 541 |
| Inside the follower range | 113 | 84 | 197 |
| In the US, kept and vetted | 52 | 63 | 115 |
| Inside the views range, no flag | 12 | 5 | 17 |
| Still in after comments and captions | 7 | 2 | 9 |
| Audience report bought | 7 | 2 | 9 |
| Added, each with a contact | 5 | 2 | 7 |

21 Dec 2026. Of the 9 with a report, 1 was ruled out on audience age and 1 on a competing sponsor named in the bio. 8 of the 17 were ruled out before a report: content not about the buyer 4, generic or almost no comments 3, medical claims 1.

**Check.**

1. The price before the round. Ours would have quoted at most about $12 and likely about $6, because nobody knows how many will need a report. The charge was $4.53. The searching and lookups alone were about $0.70.
2. Qualifiers left unread in step 5 stay unread. They are not new, so this prompt sends the agent to search again. Our 17 were never read.
3. The new searches. The prompt asks only that they differ. Our agent wrote four of its ten toward the buyer's age, because the first pass lost every TikTok creator on audience age, and 8 of the 9 reports in this round had a top band of 25 to 34.
4. More than ten. Step 5 says up to ten to contact; this step wants ten with a contact. Ours ended with 12 and had to invent a reserve list: ten to contact and four in reserve, two of them with no address.
5. New by account is not new by person. One new TikTok account belonged to an Instagram creator from the first pass.
6. The borderline cases the files mark are yours: an audience under 60% in the US, a creator who is a clinician, a creator who sells their own coaching.
7. One extra round, then stop. The prompt says so, and the agent tells you the final count.

Before the round starts, if step 5 left qualifiers unread:

Say this next (our suggestion, not run):

```
First read anyone who qualified in vetted.csv but was not read. Only then write new searches, aimed at whatever ruled people out the first time.
```

If the round ends with more than ten:

Say this next (our suggestion, not run):

```
If the round leaves more than ten with a contact, keep the ten you rank highest to contact and list the others as reserve.
```

**Next.** Open each profile, watch each video, check each address, then send the drafts yourself.

treg does: The same searches, lookups, comments and reports as steps 3 to 6, for the new creators only.

You decide: Whether ten matters, or whether seven good ones are enough.

Go deeper: [The influencer finder workflow]({BASE}/workflows/discover-creators-in-a-niche), [Claude for social media]({BASE}/social), [The AI ads playbook]({BASE}/ai-ads)

## What it costs

One run, one product, 21 Dec 2026. Spend is what treg.to charged for each call. "Starting clean" is what the same calls cost an account that has bought none of the audience reports before.

| Prompt | Time (min) | Charged | Starting clean | Calls | What it paid for |
|---|---|---|---|---|---|
| 1 Model, 2 Search brief | 0.4 | $0.00 | $0.00 | 0 | Nothing |
| 3 Find | 5.7 | $1.16 | $1.16 | 982 | 60 searches; a follower lookup for 483 accounts; a country lookup for 333; 106 bios |
| 4 Vet | 1.8 | $0.24 | $0.24 | 178 | The last 12 videos of 178 creators |
| 5 Comments and audience | 2.2 | $3.21 | $5.03 | 51 | Comments on 40 posts; 11 audience reports, 7 of them charged |
| 6 Contacts, 7 Price, 8 Drafts | 3.0 | $0.02 | $0.02 | 15 | 7 contact lookups; 8 link pages |
| 9 Back to ten | 9.8 | $4.53 | $4.99 | 762 | The same steps for the new creators; 9 audience reports, 8 of them charged |
| Whole run | 23.1 | $9.16 | $11.43 | 1,988 |  |

**The audience report is the one expensive call.** It was charged $0.455 each, about $0.46, against a listed price of $0.56. 20 were bought. We paid for 15 of them, $6.83, which is 75% of the run. 5 were charged $0 because the same account had bought those creators' reports inside the provider's 30-day window. A reader starting clean pays for all 20, $9.10, which is where $11.43 comes from. That is why everything cheap happens first: followers, country, 12 videos and comments cost cents per creator, and only the creators still standing get a report.

**What to budget.** About $1.20 for finding, $0.46 for each audience report and about 20 of them, and cents for everything else.

**The first pass and the round.** Prompts 1 to 8 took 13.1 minutes and $4.63 ($6.45 starting clean) and ended with 5 creators with a contact. The extra round took 9.8 minutes and $4.53 ($4.99) and added 7. Per creator with a contact: about $0.95 starting clean and about 2 minutes.

**Listed price and charged price.** They differed on several calls. The audience report was listed at $0.56 and charged $0.455. A contact lookup was listed at $0.0072 and charged $0.00134. A link page that was hard to load cost $0.0037 against $0.00038, and a blocked page cost nothing. Where our agent asked for a particular provider, for two pages of TikTok search and for reels with captions and dates, the call cost more than the listed price. The number to trust is the price the agent quotes before each paid step. Compare it with the charge it reports after.

**Agent time only.** 23.1 minutes is an agent's wall clock, with its own reading and deciding and the gaps between prompts. In the run, each "tell me the price and wait" was written down and treated as a yes. Your approvals, and your time opening profiles and watching videos, come on top.

**What the total is.** $9.16 is the sum of each call's own charge: 1,988 calls, 1,976 of them charged. The account balance moved by $0.45 more than that over the same time. Other sessions use the account, and we did not reconcile the difference. Claude Code's own usage is not in the total, and neither is anything you pay a creator.

**What the run did not do.** It opened no profile and watched no video. It sent nothing and contacted nobody. It did not read the 17 qualifiers the cap left out. It ran on the same day as an earlier run with similar searches, and 76 of its 293 creators also appear in that run's files, so it is not an independent sample.

**The rule.** Do everything cheap first. Ask for the price before every paid step, and read the charge after it.

## What we learned building this

This was the sixth run of the method. The earlier runs that reached a final count ended with 5, 3, 3 and 6 creators we could write to. This one ended with 12. What changed between them is the most useful part of this page.

| Run | How it found creators | Ended with |
|---|---|---|
| An earlier run | Searched for words in profile bios | 3 |
| The run before this one | Searched for videos the buyer watches | 6 |
| This run | The same, with every creator vetted and one large video treated as a note | 12 |

1. **Searching profile bios found brands, clubs and sponsored professionals.** The run that searched for words a creator might put in a bio dropped 49 of the 129 accounts in the follower range (38%) as a brand, club or media account. One phrase, "run club", returned 26 accounts in range and all 26 were clubs. It ended with 3.
2. **Searching for the videos the buyer watches found real people.** We stopped searching for creators and searched for what the buyer types, then collected who posted the videos. In the next run 150 of the 156 US accounts in range (96%) were real individuals. In this one, 178 of 189.
3. **Judging Instagram on reels only made nearly everyone measurable.** Across all post types, a view count came back on 261 of 552 Instagram posts (47%), and 34 of 46 Instagram creators were flagged as having too little to measure. Reading reels only, 50 of 52 had enough. In this run 292 of the 293 creators vetted had 6 or more videos to measure.
4. **Checking the country before paying stopped reports being wasted.** In one early run 9 of 15 audience reports went on the wrong country. A country lookup costs $0.001 to $0.002, so it now runs for everyone at the find step. In this run all 20 reports went to a creator in the US.
5. **One outlier video is a pricing note, not a reason to discard.** The run before this one flagged anyone whose best video was more than ten times their median, and that flag alone removed 12 of the 37 creators inside the views range. Here it is a note. 24 of the 54 qualifiers carry it, and so do 5 of the 12 creators with a contact. The cost is honest: the estimate for those creators deserves less trust, and the offer is priced on the median.
6. **Vet everyone found.** The run before this one vetted 80 of its 150 creators and left 70 unread. Vetting all 178 here cost $0.24.
7. **TikTok gave very little for this buyer.** 166 TikTok creators vetted, 2 with a contact: 1 in 83. Instagram: 127 vetted, 10 with a contact, 1 in 13. Most TikTok medians were under 5,000 views (133 of 166), and 4 of the 6 TikTok audiences we bought a report for were mostly aged 18 to 24, for a buyer aged 25 to 40. You may drop TikTok for a buyer like this one and save part of the find and vetting cost. That is one buyer in one run.

**What did not change.** About 1 creator in 24 of those vetted ends with a contact: 12 of 293 here, 6 of 147 in the run before. The method did not get better at picking. It reads more people for less, and stops discarding people for the wrong reason. And the two runs were made on the same day with similar searches, so part of the gain from 6 to 12 is the same pool read more fully.

**The rule.** Search for what your buyer watches, not for creators. Then check the cheap things before the expensive one.

## Rules that apply to paid creator posts

Facts from the US Federal Trade Commission's own pages, read on 21 Dec 2026. Nothing here is legal advice. We looked only at the United States; other countries have their own rules, and we did not research them.

### United States: disclosing a paid or gifted post

The FTC's guide for influencers says: "Disclose when you have any financial, employment, personal, or family relationship with a brand." It says a financial relationship is not limited to money, and that free product counts: a creator should "make a disclosure even if you weren't asked to mention that product".

On how: "Place it so it's hard to miss." "The disclosure should be placed with the endorsement message itself." On wording: "It's fine (but not necessary) to include a hashtag with the disclosure, such as #ad or #sponsored."

Source: [FTC: Disclosures 101 for Social Media Influencers](https://www.ftc.gov/business-guidance/resources/disclosures-101-social-media-influencers)

### United States: the brand's part

The FTC's questions and answers on its Endorsement Guides say: "Advertisers need to have reasonable programs in place to train and monitor members of their network." And: "Your company is ultimately responsible for what others do on your behalf."

Source: [FTC's Endorsement Guides: What People Are Asking](https://www.ftc.gov/business-guidance/resources/ftcs-endorsement-guides-what-people-are-asking)

In this playbook the ask in `brief.md` included the platform's paid partnership label, and no message is sent by the agent. What your agreement with a creator must say is a question for a lawyer, not for this page.

**The rule.** If you pay or send product, the post says so. Agree it before the video is made.

## Where practitioners disagree

From public videos, long posts on X and Reddit threads by people who run creator campaigns, June to December 2026. Both sides of each are working practitioners. We do not settle any of them.

1. **A flat fee, or pay per view.** Some pay a flat fee per video and never per view. Others pay a base plus a bonus for views, or a rate per thousand views with a cap. This playbook prices a flat fee from median views.
2. **Follower count and engagement rate, or views.** Many tools and buyers rank creators by followers or engagement rate. Others call both weak and go by recent average or median views and what the comments say. This playbook uses median views and reads the comments.
3. **Small creators, or larger ones.** Some say the value is in small and mid-size accounts. Others say followers do not matter and hire anyone who has had one viral video. Others again find larger creators better at trust. This playbook looked at 5,000 to 50,000 followers, which was a guess.
4. **Gifting, or paying.** Some brands with a physical product start by sending it free. Creators in the same threads say a gifted product does not oblige them to post, and that a brand that wants a post should pay. Step 1 compares both for your budget.
5. **A platform, or a search by hand.** Some find creators by hand on the app, to learn what a good fit looks like, or pay for an influencer database. Others have an agent search with a data source, as here. Some say public numbers are enough to vet; others want audience data or the creator's own analytics. This playbook uses both: public numbers first, then one audience report.

## Glossary and questions

- **Creator**: A person who posts videos to their own audience. This page uses creator and influencer for the same thing.
- **Micro influencer**: A creator with a small audience. No size is agreed. The run looked at 5,000 to 50,000 followers.
- **Median views**: The middle value of a creator's recent videos. Half got more, half got less. One viral video does not move it (step 4).
- **Reel**: A short video on Instagram. The run measures Instagram creators on reels only.
- **Pinned video**: A video the creator fixed to the top of their profile. It is often their best, so it is left out of the median.
- **Paid partnership label**: The platform's own mark on a sponsored post. It is not the same as the word ad in a caption.
- **Audience report**: A data provider's estimate of who follows a creator: countries, age bands. The one expensive call in the run (step 5).
- **Per thousand views**: A way to size a fee: the fee divided by expected views, times 1,000. Practitioners often call it CPM.
- **UGC**: User-generated content. In a UGC program you pay for videos to use on your own channels and ads.
- **Gifting**: Sending free product with no fee and no promise of a post.
- **Link page**: The page behind the link in a bio, listing a creator's other links.
- **Email button**: A contact button on a business profile. It shows in the app, not in a browser (step 6).
- **Break-even**: The number of sales that would pay for the plan (step 7).

### Do I need an influencer marketing platform?

No, not for a first list of about ten. This workflow uses no influencer platform subscription and no creator database. The agent searches Instagram and TikTok for videos, reads public profiles, videos and comments, and buys one audience report for each finalist through treg.to, which you pay for by the call. What you give up is what a platform keeps for you: a saved database, campaign tracking, contracts and payments. This playbook stops at a drafted first message. Practitioners disagree on whether a platform or a search by hand is better, and the page lists both views.

### How do I know an influencer's views are real?

You cannot know for certain from outside the account. The run checks what is public: the median views of the last 12 videos, with pinned videos and other accounts' videos left out, the date of the newest video, how many were posted in the last 30 days, whether the comments are about the content or generic, and an audience report with the top country and the top age band. It does not detect bought views or followers, the audience report is a data provider's estimate, and in our run nobody opened a profile or watched a video. Before you pay, ask the creator for a screenshot of their own analytics.

### How much should I pay a small creator?

There is no single market price, and this page does not claim one. As an example only, our run priced each offer on the creator's median views at three rates: $10, $20 and $30 per thousand expected views. For creators with a median of 5,161 to 15,100 views, that gave fees from $52 to $151 at $10 and from $155 to $453 at $30. Ten creators came to $1,221, $2,443 and $3,663, so they fit a $3,000 budget at $10 and $20 and not at $30. A creator may quote more, and an agency or manager often will.

### How do I find a creator's contact?

Use only what the creator publishes. The agent reads the email in the bio, the address behind the profile's Email button and the link page in the bio, and writes down where each address is published. In our run 12 of 14 creators had one: 8 in the bio text, 3 behind the Email button and 1 on the link page. 4 of the 12 were an agency's or manager's address, and 2 creators published none. An address behind the Email button can only be confirmed in the app, so open each profile before you write. The agent guesses no address.

### What does it cost?

Our run on 21 Dec 2026 was charged $9.16 on treg.to for 1,988 calls. A reader starting clean would pay about $11.43, because 5 of our 20 audience reports had already been bought on the same account and were charged $0. The audience report is the one expensive call, about $0.46 each. Finding the creators cost $1.16 and every other step cost cents. Claude Code's own usage is separate, and so is what you pay the creators.

### Does it work on TikTok?

For this buyer, barely. In our one run, for a product bought by people aged 25 to 40, 166 TikTok creators were vetted and 2 ended with a contact. 133 of the 166 had a median under 5,000 views, and 4 of the 6 TikTok creators that got an audience report had a top age band of 18 to 24. Instagram gave 10 from 127 vetted. That is one run for one buyer. We did not test a product with a younger buyer.
