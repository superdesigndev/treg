# The job search playbook (2026), with Claude Code

Eleven steps for a job seeker who is not a programmer. Each step is a prompt to type, what comes back and what to check. It does not apply for you. It finds what is real, cuts most of it for free, shows you what a posting hides, such as who the role reports to, and leaves you with a short list of open jobs and a resume in which every line traces to a fact you wrote. We ran it once, in Claude Code, on 21 Dec 2026, for one made-up job seeker: 229 postings found, 174 kept, 111 cut for free on the reader's own hard rules, 63 checked on the company's own page (48 live), 2 clear "apply" and 4 "maybe". One "apply" was dropped after the agent found who the role reports to. Two resumes, every claim traced to the facts file (112 of 112 supported). About 20 minutes of agent time and about $0.65 for a first-time reader; the run itself was charged $0.51, because one source charged nothing for rows the account had already bought that day. By hand we estimate about 11 hours; the basis is under "What it costs". Few targeted applications, not hundreds. The agent never applies, never submits, never logs in as you and never sends. The page: {BASE}/ai-job-search

## Can Claude Code help with a job search?

Yes, with the desk work, not with the applying. You describe each job in a prompt and Claude Code does it in a folder on your computer: it writes down your facts and what you want, finds postings through a data tool such as treg.to, cuts the ones that break your own hard rules, checks the rest on the company's own page, reads each posting against your facts, researches the company and who the role reports to, writes a resume that uses only your facts, and has a fresh chat check every line. It never applies, never submits a form, never logs in as you and never sends a message. You choose the jobs, press Submit and send every note. This playbook is the eleven prompts, in order, with what came back when we ran them once on 21 Dec 2026 for a made-up job seeker.

## Where to start (symptoms and steps)

- Hundreds of applications, no replies. Go to steps 1, 3
- An AI-written resume reads like everyone else's, or says things you did not do. Go to steps 7, 8
- You cannot tell which postings are real, stale or reposted. Go to step 4
- The same job turns up on every site, under five cities. Go to step 2
- Tailoring each resume by hand takes an hour. Go to steps 1, 7
- You never reach a person. Go to steps 6, 10
- You worry that a posting is a scam. Go to steps 4, 5
- You have lost track of what you applied to. Go to step 11

## Why not let the agent apply for you?

Before you start

This playbook is for a few targeted applications a week, not hundreds. The agent never applies, never submits a form, never logs in as you and never sends a message. There are two reasons: what the job boards' own terms say, and what people who tried mass applying report. The quotes below are from the pages named, read on 21 Dec 2026. Nothing on this page is legal or career advice, and nothing here promises an interview or an offer.

### Indeed's terms

Indeed's Terms of Service, marked "Last Updated: September 29, 2026", say: "Use of any automation, scripting, or bots to automate the Indeed Apply process outside of Indeed's official vendors and tooling is prohibited." About your account they say: "If you intentionally or negligently allow any other person or automated system to access or use your account, you are, to the extent permitted by applicable law, fully responsible for all actions taken through your account."

Source: [Indeed: Terms of Service](https://www.indeed.com/legal)

### LinkedIn's terms

LinkedIn's User Agreement, marked "Effective on November 3, 2025", lists among its don'ts: "Use bots or other unauthorized automated methods to access the Services, add or download contacts, send or redirect messages, create, comment on, like, share, or re-share posts, or otherwise drive inauthentic engagement". The agreement does not name job applications. LinkedIn's help page on prohibited software, marked "Last updated: 2 weeks ago" when we read it, says: "we don't permit the use of unauthorized third party software, including "crawlers", bots, browser plug-ins/extensions, or AI agents that copy data, modify the appearance of, or automate activity on LinkedIn's website." And: "Any member who uses tools for such purposes is in violation of the User Agreement. This means that they risk having their account restricted."

Source: [LinkedIn: User Agreement](https://www.linkedin.com/legal/user-agreement), [LinkedIn Help: Prohibited software and extensions](https://www.linkedin.com/help/linkedin/answer/a1341387)

### What people who tried mass applying report

1. The research behind this page read the transcripts of ten video walk-throughs of a job search with Claude. Nine keep the person on Submit and Send. The one that let the agent submit applications reports: "almost in all of them I got rejection email. So, for none of them I got recruiter's call." [The video](https://www.youtube.com/watch?v=bW2MX_sH4rM).
2. One job seeker on Reddit compared two searches of their own: 222 applications, 18 interviews and 2 offers in 2024; 29 applications, 6 interviews and 1 accepted offer in 2026, with Claude answering apply, maybe or skip for each posting. They add: "No, Claude didn't get me hired." [The post](https://www.reddit.com/r/claude/comments/1y6dnnf/how_claude_helped_me_land_a_job_with_87_fewer/).
3. Greenhouse, which sells hiring software, surveyed 1,347 recruiters and hiring managers and said on 19 Nov 2026: "nine in ten U.S. employers (90%) believe they've turned away real candidates because those applications seemed fake or AI-generated." It is a vendor's survey. [The release](https://www.greenhouse.com/newsroom/nine-in-ten-employers-believe-theyve-turned-away-real-candidates-as-ai-floods-job-applications).
4. Ashby, which also sells hiring software, wrote on 14 Dec 2026: "Ashby's Candidate Fraud Detection checks the device, IP address, email address, and phone number behind an application to spot fake applicants." [The post](https://www.ashbyhq.com/blog/recruiting/candidate-fraud).

These are people's and vendors' own reports, not measurements, and we did not test mass applying. Apart from one tool builder's own claim, no source the research read showed interviews won by auto-apply.

**What the agent does touch.** It never opens LinkedIn or Indeed and never uses an account of yours. Job listings and public profiles reach it through data tools in the treg.to catalog, which you pay for by the call. Applying, and sending a note, stay with you.

**The rule.** You press Submit. You send every note.

## How do I start a job search with Claude Code?

Step 0 · Start · Setup

You need Claude Code, a page of true facts about your work, and about fifteen minutes. No code. Every step after this one is a prompt (the text you type to the agent). It ends in a file, and the next step reads that file. A `.md` file is plain text. A `.csv` file is a table that opens in Excel or Google Sheets.

1. **Install Claude Code** and open it in an empty folder. Use one folder for your whole search. We ran these prompts in Claude Code. They are plain text and should work in Claude Cowork or Codex, which we did not test.
2. **Set up treg.to.** Paste the line below into Claude Code and follow it. A new verified account gets $1.00 of credit, once. A first run of this page would cost about $0.65.
3. **Save the rules** below as `rules.md`. The agent reads this file in every step.
4. **Save your own facts** as `me.md`, in the shape of the example. Write it yourself, in your words.

Paste into Claude Code:

```
set up treg - https://treg.to/llms.txt
```

Rules.md · save this file first:

```
Rules for this folder.

You never apply for a job, never submit a form, never send a message, and never log into
any site. You never use my account on LinkedIn, Indeed or any job board. I press Submit
and I send every note. No applying in bulk: I choose a few jobs a week.

Never write anything about me that is not in facts.md. Keep my verbs: if I wrote
"managed", do not write "owned", "led" or "drove". A tool I named is not a duty: do not
say what I did with it unless facts.md says.

Use treg for data. You may read a person's public profile through a data tool, never
through my account.

Before any step that will cost more than $1, tell me the price and wait for my yes.
Under $1, go ahead, and tell me afterwards what it cost.

No em dashes in anything you write for me.
```

Example · me.md · write your own in the same shape:

```
Name: Sam Rivera (made up for this example)
Now: Customer Success Manager at a 60-person B2B software company in Denver, 4 years. Before that, 3 years in account management at a marketing agency.
Want: a Customer Success or Account Management role, senior or lead level, at a software company with 50 to 500 people. Remote in the US, or hybrid in Denver.
Pay: $105,000 base or more.
Must have: a product I can explain to a non-technical buyer; a manager who has run customer success before.
Will not do: pure sales roles with a new-business quota; crypto; anything requiring relocation.
What I have done: managed 45 accounts worth $2.1M a year; renewal rate 94% last year against a team average of 88%; built the onboarding checklist the team still uses; ran quarterly reviews with customers' directors; trained two new hires.
What I have NOT done: managed people formally; owned a budget; worked with enterprise accounts above $250k a year; used Gainsight (we use HubSpot and a spreadsheet).
```

The job seeker in the example, Sam Rivera, is made up, and so are the two employers in Sam's history, Pinecrest Software and Brightline Agency. The postings, companies and people the run found are real, so none is shown. People appear as the hiring manager or Person A, B and C; companies in examples have invented names such as Northwind Software; and every example on this page is rewritten, not copied.

The line that matters most in `me.md` is the last one: what you have **not** done. It is what stops a resume from saying you did.

**Check.**

1. The $1 line in `rules.md`. It lets any step under $1 run and tells you the cost afterwards. In our run that let one lookup of $0.154 through without a word (step 6). If you want to hear about smaller charges first, change the line to "tell me before any single lookup over 10 cents". We did not run that wording.

**Next.** Type the prompt in step 1.

## How do I tell Claude what I have done and what I want?

Step 1 · Facts · Run 21 Dec · $0

Symptom: The agent starts writing a resume from one paragraph about you, and fills the gaps itself.

**You have.** `rules.md` and `me.md` from the start page.

Type this:

```
Read rules.md and me.md. Write two files and invent nothing.

facts.md: my name and a contact line, then everything true about my work as plain
bullets, in my words: each job with its dates, each result with its number, each tool I
named, and a section "Not done" with everything I say I have not done.

criteria.md: the job titles to search for, plus up to five nearby titles I may not have
thought of, with one line each on why I fit; the kind and size of company I want; my pay
floor; my locations; my must-haves; my will-not-do list. Beside each line say where it
can be checked: in a job posting, in a job source's company data, on the company's own
site, or only by asking someone.

Then list what a resume needs that me.md does not give. Mark each item "needed" (no
resume can go out without it, or it changes what one of my numbers means) or "nice to
have". Ask me the "needed" questions one at a time and write each answer into facts.md
in my words. Show me the "nice to have" list once and add whatever I answer. Leave
anything still open under "Still missing" in facts.md.
```

**You get.** `facts.md`: your name and contact line, then everything true about your work as plain bullets, with a section "Not done". And `criteria.md`: the titles to search, the kind and size of company, your pay floor, places, must-haves and will-not list, each with where it can be checked. Before it finishes, the agent asks you for what a resume needs and `me.md` does not give. Ours found 13 such things: 8 it marked "needed" and asked one at a time, 5 "nice to have" it showed once as a list. All 13 were answered, so "Still missing" was empty. It took 0.4 minutes and no treg.to charge. In the test nobody sat at the keyboard: the questions were answered from a block of answers written beforehand, in the job seeker's words.

What came back · facts.md and criteria.md for the made-up job seeker, shortened:

```
facts.md
Sam Rivera
Denver, CO. sam.rivera@example.com. 303-555-0142.

Results at Pinecrest Software
- Managed 45 accounts worth $2.1M a year. The $2.1M is yearly recurring subscription revenue across my 45 accounts.
- Renewal rate 94% last year against a team average of 88%. "Last year" is calendar year 2025, counted by number of accounts.

Not done
- Have not managed people formally.
- Have not used Gainsight.

Still missing
- Needed: nothing.

criteria.md
- 50 to 500 people. Check: in a job source's company data mostly; rarely in a posting.
- A manager who has run customer success before. Check: rarely in a posting; the manager's public career history; by asking.
```

**Check.**

1. Every bullet in `facts.md` is something you wrote or said, in no stronger words. Every later step trusts this file. If a fact is wrong here, the resume, the check and the note all agree with the mistake, and only you can catch it.
2. "Still missing" has nothing marked needed.
3. Which questions are "needed" is the agent's call. Ours put 8 of 13 there, among them the two that change what a number means (is the $2.1M recurring revenue; which year the 94% covers and how it was counted). Another agent could mark those "nice to have". Answer the whole list.
4. The nearby titles. The five ours suggested came from the agent's own knowledge of the field, not from data. Delete the ones you would not take.
5. Lengths of time. Ours dropped "4 years" and "3 years" once it had exact dates, and in step 7 it had to work "three years" out again from the dates. If you gave a length of time, tell the agent to keep it beside the dates.
6. Two files, not one. `criteria.md` is for the search and never goes into a resume.

**Next.** With both files read and corrected, type the prompt in step 2.

treg does: Nothing in this step. Claude Code works from your own words.

You decide: What is true about you, and which titles you would take.

## How do I find job postings from more than one kind of source?

Step 2 · Find · Run 21 Dec · $0.19

Symptom: You scroll one job site, the same job shows up under five cities, and you cannot tell which listings are copies.

**You have.** `criteria.md`.

Type this:

```
Using treg, find job postings from the last 30 days that match criteria.md. Use at least
two job sources of different kinds, and tell me what each one is: postings read from
companies' own career pages, or a job board aggregator.

Save jobs.csv with one row per posting found: title, company, location, remote or hybrid
(or "not stated"), pay if shown, date posted, source, kind of source, link, the search
that found it, a note, and a first column "kept" or "removed" with the reason.

Remove only: the same job found twice; the same job listed by one employer under several
cities (keep one, and say in its note how many copies there were); jobs in a place I
cannot work; job titles that plainly break my will-not-do list. If a listing does not say
remote or hybrid, keep it. Do not judge fit yet.

Tell me: how many postings each source returned, how many you removed for each reason,
and which search titles found little worth keeping, so I can drop them next time.
```

**You get.** `jobs.csv`: one row per posting found, each marked "kept" or "removed" with the reason. Ours ran 8 searches in 3 sources and found 229 postings: 124 from a source that reads companies' own career pages and hiring systems, 75 from a job board aggregator (a source that collects postings from many places), and 30 from an index of LinkedIn's public job listings, which we call the listings index below. 55 were removed and 174 kept, from 158 employers. It took 1.4 minutes and was charged $0.19.

- Found, 8 searches: 229
- Same job, other cities: 34
- Same job found twice: 15
- Place or arrangement: 4
- A will-not title: 2
- Kept: 174

21 Dec 2026, one job seeker. Of the 15 found twice, 8 were the same job in two sources. Of the 174 kept, the median age was 6 days: 57 were 3 days old or less, 37 were older than 14 days and the oldest was 28. Pay was shown in the listing for 112 of 174. Remote or hybrid was "not stated" for 38, and they were kept.

The shape of the file · invented rows, made-up companies:

```
jobs.csv
kept or removed,reason,title,company,location,remote or hybrid,pay if shown,date posted,kind of source,link,search that found it,note
kept,,Senior Customer Success Manager,Northwind Software,Remote (US),Remote,110000 to 130000 USD,2026-12-17,company career pages,[link],senior customer success titles remote,
kept,,Senior Account Manager,Harborline Systems,Denver CO,not stated,,2026-12-09,job board aggregator,[link],account titles Denver,remote or hybrid not stated
removed,same job under other cities,Account Manager (Paid Media),Lakeshore Agency,Austin TX,not stated,,2026-12-15,job board aggregator,[link],account titles remote,copy of the row above it
```

**Check.**

1. The rows removed for "a place I cannot work". Ours removed 4. One was a job in the reader's own city that was on site, where the reader had asked for hybrid. That is an arrangement you did not ask for, not a place you cannot work, and the prompt does not tell the two apart. Read those rows.
2. "The same job under several cities" can hide behind different titles. One employer filled 29 of the 75 aggregator rows with two jobs, each under a different city and a different specialty name. A title match does not catch that. Our agent compared the listing texts, which were 80 to 99% the same, and kept 3 of the 29. If one employer is more than a tenth of a source's rows, ask the agent to say so.
3. A duplicate can still get through. Ours kept one job twice because two sources spelled the employer's name differently. Step 4 caught it.
4. How old the kept rows are. Sort by date posted.
5. Which searches earned their place. The agent has to name the search titles that found little worth keeping. In ours, the career-page search on account manager, renewals and onboarding titles and both aggregator searches kept 89 rows between them, and none ended as "apply" or "maybe". Drop those next time.
6. A source with no listing data. All 20 kept rows from the listings index had no remote or hybrid field, no pay and no company data. Step 3 cannot cut such rows for free.
7. The charge. The aggregator charged $0 for its 75 rows because our account had already bought the same rows earlier that day. A first-time reader would pay about $0.147 for them, so this step would cost about $0.33.

**Next.** Step 3 cuts this list without spending anything.

treg does: Searches job postings by title, place and age in more than one kind of source. Priced per posting returned.

You decide: Which titles to search, and whether each removal is right.

Go deeper: [Jobs API]({BASE}/jobs-api), [How to build a job hunt agent]({BASE}/blog/job-hunt-agent), [Pricing]({BASE}/pricing)

## How do I cut a list of job postings without paying to read each one?

Step 3 · First cut · Run 21 Dec · $0

Symptom: You open every posting to find out it pays under your floor or the company has 10,000 people.

**You have.** `jobs.csv` and `criteria.md`.

Type this:

```
Make a first cut of the kept rows in jobs.csv, using only what the job sources already
gave you. Spend nothing in this step.

Cut a posting only when the listing data plainly shows one of these: the top of the
stated pay is under my floor; the title is below my level; the company's size is outside
my range; the company is not the kind I want; the place is one I cannot work; the title
or text breaks my will-not-do list. If the data for a rule is missing, do not cut on it.

Before you cut on a source's own label for size or kind of company, read the first lines
of the listing text and check the label fits what the company says about itself. A
posting by a recruiter or staffing agency is not a reason to cut: write "recruiter" in
its note.

Save first-cut.csv: every kept row from jobs.csv with a first column "through" or "cut",
the rule that cut it, the value that decided it, and whether that value came from the
posting or from the source's data about the company. Tell me the counts for each rule.
```

**You get.** `first-cut.csv`: every kept row marked "through" or "cut", with the rule that cut it, the value that decided it and whether that value came from the posting or from the source's data about the company. A hard rule is one of your own lines that a listing can break on its face: pay floor, level, size and kind of company, place, will-not list. Ours cut 111 of 174 (64%) and let 63 through, in 1.7 minutes, at no charge. Those 111 never reached a paid page check.

- Kept in step 2: 174
- Company size out of range: 61
- Pay under the floor: 23
- Not the kind of company: 19
- Title below level: 7
- A will-not in the text: 1
- Through: 63

Where the deciding value came from: the source's data about the company 66 (61 size, 5 kind), the posting's own pay field 23, listing text the agent read 15, the title and the source's level field 7. Through: 35 career-page rows, 8 aggregator rows and all 20 listings index rows.

The shape of the file · invented rows, made-up companies:

```
first-cut.csv
through or cut,rule,value that decided it,where the value came from,title,company,note
cut,size,1001 to 5000 people,the source's data about the company,Senior Customer Success Manager,Bluepeak Cloud,
cut,pay,top of range 95000 USD,the posting's pay field,Senior Account Manager,Harborline Systems,
through,,,,Senior Customer Success Manager,Northwind Software,
through,,,,Senior Customer Success Manager,[a recruiter],recruiter; size and kind not judged
```

**Check.**

1. A source with no listing data cannot be cut for free. All 20 listings index rows went through, because that source gave no pay, size, kind or arrangement. 16 of them were then skipped in step 4, 12 for reasons the listing data would have shown. Ask the agent how many rows had no data to cut on.
2. A recruiter's posting carries the recruiter's company data. For those rows the source described the recruiting firm (2 to 10 people, "Corporate Services"), not the employer. Left alone, the size rule would have cut 9 recruiter rows for the recruiter's size. Our agent stopped judging size and kind on recruiter rows and read their text: 5 named a kind of employer that is plainly not software and were cut on that, and 7 went through marked "recruiter". The prompt does not say this. If yours cuts recruiter rows on size, tell it not to use the source's company data for them.
3. The 61 size cuts and the 19 kind cuts. Size is a band from the source's data, not from the posting. 14 of the 19 kind cuts came from the agent reading the first lines of the listing, which is a judgement. Skim both.
4. A source's label can be wrong. Ours kept 3 rows labelled "Finance" or "Advertising" whose text described a software platform. One of them was later chosen.
5. "Title below my level" needed a rule the agent made up: no senior word in the title and the source marks the job mid-level or lower. That cut three jobs under a title `criteria.md` itself had suggested, one of them paying $114,500 to $134,500. Read the 7 level cuts, and ask which titles from `criteria.md` were cut that way.
6. A pay field can be nonsense. Two rows said "8.0 USD hourly" and "50.0 USD hourly". Ours did not cut on them.
7. To move a row back, change the word "cut" to "through".

**Next.** Step 4 checks the rows marked "through" on the company's own page. It is the first step after the search that costs money.

treg does: Nothing in this step. The agent uses what the job sources already returned.

You decide: Whether each cut is right, above all the ones decided by a source's data about the company.

## How do I check a job posting is real and still open, and whether it fits?

Step 4 · Real and fit · Run 21 Dec · $0.07

Symptom: You tailor a resume for a job that closed last month, or that the company's own site never listed.

**You have.** `first-cut.csv`, `criteria.md` and `facts.md`.

Type this:

```
For each row marked "through" in first-cut.csv, do two things and save the result as
fit.csv. If this will cost more than $1, tell me the price first.

A. Check it on the company's own page.
- Find the same job on the company's careers page or its hiring system page (Greenhouse,
  Lever, Ashby, Workday and the like) and give me that link. Do not guess a link.
- Status is one of: live (you read the job there today), could not read (give me the
  link to open myself), not on company page, closed.
- Save the full text of each live posting in a folder called postings, named
  [company]-[title].txt. Before you call a posting live, check that the saved text
  contains the job's duties and requirements, not just the title.
- If you could not read the company's page but the job source gave you the full text,
  save that copy, say in the file that it is the source's copy, and use it for part B.
- Days old. "Reposted": answer yes or no only when you have two dates to compare, and
  show both; otherwise "cannot tell".
- Where the company's page says the job is based, if that differs from the listing.
- "Recruiter" if a recruiter or staffing agency posted it. That is not a scam sign.
- Scam signs, found by reading the text and not by matching words: asks me to pay a fee,
  buy equipment or deposit a check; a lot of money for little work; contact only by
  text, WhatsApp or Telegram; applications to a personal email address. Quote the line.
  A company's own warning about scams is not a scam sign.

B. Score fit by reading the saved text against criteria.md and facts.md.
- For the level, the pay floor, the location, the kind and size of company, each
  must-have and each will-not: quote the line of the posting that settles it, or write
  "not stated". If your answer comes from the job source's data and not from the
  posting, say so.
- List what the posting asks for that is in my "Not done" list, and what it asks for
  that is not in facts.md at all.
- One verdict: apply, maybe or skip, with a one-line reason. I expect most to be skip.
  Do not round a gap up and do not give a score out of 100.

Sort fit.csv: apply first, then maybe, then skip, newest posting first within each. Put
an empty first column called "mine". Tell me the counts for each status and verdict, and
which postings you read in full.
```

**You get.** `fit.csv`, sorted apply, maybe, skip, with an empty first column called "mine", and a folder `postings` with the saved text of each posting. Part A is the check: is the job on the company's own careers page or hiring system page today. A hiring system, also called an applicant tracking system, is the software a company uses to list its jobs and take applications. Part B is the fit: each of your criteria with the line of the posting that settles it, or "not stated". Ours checked 63 postings in 6.1 minutes for $0.07 and saved 55 texts. 22 of the 63 were checked at no charge through hiring systems' public feeds.

- Checked: 63
- Live on the company's page: 48
- Could not read: 7
- Not on a company page: 8
- Closed: 0

Live means read on the company's page or hiring system that day, with duties and requirements in the saved text. All 7 that could not be read were scored from the job source's copy of the text. 5 of the 8 not on a company page were recruiter or job-broker postings. Recruiter postings: 7. Scam signs after reading the quoted lines: 0.

| Kind of source | Checked | Live | Could not read | Not on a company page |
|---|---|---|---|---|
| Companies' own career pages | 35 | 32 | 3 | 0 |
| Job board aggregator | 8 | 2 | 0 | 6 |
| Listings index | 20 | 14 | 4 | 2 |

By kind of source. Listed under one place while the company's page says another: 9, all from the listings index. Reposted, answered only where two dates were shown: yes 14, no 21, cannot tell 28.

- Scored by reading: 55
- Apply: 2
- Maybe: 4
- Skip: 49

Not scored: 8, the rows not on a company page. So 6 of 229 found (2.6%) were worth a second look and 2 of 229 (0.9%) were a clear "apply". Why 49 were skipped, in the agent's own grouping: asks for something in "Not done" or for years the reader does not have 22; a requirement with no match in facts.md 12; company size from the source's data 6; place 4; a sales or non-software job under the title 3; pay under the floor once the text was read 2. Pay was not stated in 15 of 55 postings. Who the role reports to was not stated in 44 of 55; 2 of 55 name a person.

The shape of one row of fit.csv, turned on its side · invented, made-up company:

```
mine:
verdict: maybe
reason: Hybrid in Denver, pay above your floor. 4 of the posting's 10 requirements have no match in facts.md.
company page link: [link]
status: live (read on the company's hiring system page today; the text has duties and requirements)
days old: 2
reposted: no (listing dated 2026-12-19; company page dated 2026-12-19)
pay floor: "$120,000 to $150,000 base"
kind and size of company: "Northwind Software builds scheduling software for clinics." Size 51 to 200 (from the job source's data, not the posting)
must-have, manager has run customer success: not stated
asks for something in my Not done list: none
asks for, not in facts.md: expansion targets; technical onboarding
how much I read: full
```

**Check.**

1. A "live" page can be an empty shell. One company page came back with the headings for responsibilities and requirements and nothing under them. The agent's own test saw two headings and called it live. It was caught only when the text was opened to score it. Open the company page of every "apply" and "maybe" yourself, and confirm it is the same job and still open, before you tailor anything.
2. The same job, or one that looks like it. One lookup matched a similarly titled job in another country; the two titles were 85% alike. Check that the title on the company's page is the title in the listing.
3. "Reposted" is said only when two dates are shown. 35 of our 63 got a yes or a no, each with both dates. For 6 of the 14 "yes" rows the second date came from another job source's record of the company page, not from the page itself, and the file says which. With one date the answer is "cannot tell".
4. "Not stated" is a question for you, not a pass. Both of our "apply" rows had pay not stated.
5. The 7 "could not read" links. Each was scored from the job source's copy of the text, and the file says so. One of them was a "maybe" paying $135,000 to $155,000. Open the link if the title interests you.
6. The 8 rows not on a company page got no verdict, though the job source held their text. They sit at the bottom as "not scored". If one interests you, ask the agent to score it from the source's text and mark the verdict "unconfirmed".
7. How much was read. Ours read 9 postings in full and 46 by key lines that a script pulled out. Two verdicts rested on a line that could have been misread out of context; both were skips. Read every "apply" and "maybe" in full yourself.
8. The 9 rows whose company page names a different place from the listing.
9. The prompt is about 420 words. It ran as one step. Paste all of it.

### Then you choose

Put an x in the "mine" column beside the jobs you will go after. Few is right: three to five a week. Our test marked 3: both "apply" rows and the best "maybe" by pay and place.

**Next.** Step 5 researches the companies behind the rows you marked.

treg does: Finds the company page behind a listing and reads it, and searches the web when the lookup misses. Hiring systems' public feeds cost nothing.

You decide: Which jobs get an x. The verdict is the agent's reading; the choice is yours.

Go deeper: [Jobs API]({BASE}/jobs-api), Spot a fake job, [Pricing]({BASE}/pricing)

## How do I research a company before I apply?

Step 5 · Company · Run 21 Dec · $0.06

Symptom: You learn in the second interview that the company is a tenth of the size you wanted, or that its name is shared with a firm people complain about.

**You have.** `fit.csv` with an x beside the jobs you chose.

Type this:

```
Using treg, research the company behind each job I marked with an x in fit.csv. If this
will cost more than $1, tell me the price first. Save company-notes.md with, for each
company, and a link beside every fact:

- What the product does, in words I could say to a non-technical buyer.
- How many people work there. Say if the source gives a band and not a number.
- Anything dated from the last six months: funding, layoffs, a launch, a merger. Give
  the date and the link. If you find nothing with a date, write "nothing dated found".
- What comes up when you search the company's name with "scam", "review" and
  "complaint". If other companies share the name, say which company each result is
  about and leave out the ones that are not this one.
- If the posting states no pay: any pay range the company shows on another of its own
  postings for a similar role, with the link. Otherwise write "ask in the first call".
- At the top of each company's section: anything you found that breaks one of my
  must-haves or will-nots, or "nothing found against my criteria".
```

**You get.** `company-notes.md`: for each company, what the product does in plain words, how many people work there, anything dated from the last six months, what a search for its name with "scam", "review" and "complaint" brings up, a pay range if another of its postings shows one, and at the top anything that goes against your criteria. A link sits beside every fact. Ours covered 3 companies in about 780 words, in 1.9 minutes, for $0.06.

| What was looked for | Found |
|---|---|
| The product in plain words | 3 of 3 |
| Headcount | 3 of 3, all as a band, not a number |
| Dated news from the last six months | 2 of 3 |
| Scam, review and complaint searches | nothing alarming, 3 of 3 |
| Searches that returned another organisation with the same or a similar name | 3 of 3 |
| An employee rating clearly about this company | 1 of 3 |
| Pay on another of the company's postings, where the posting stated none | 0 of 2 |
| Something against the reader's criteria | 1 of 3 |
| Jobs dropped because of company research | 0 of 3 |

21 Dec 2026, three companies.

The shape of one company's notes · invented, made-up company:

```
Northwind Software: Senior Customer Success Manager
Against my criteria: size. One source says 11 to 50 people, another 51 to 200. Your range starts at 50.
- Product, in plain words: clinics use it to book appointments and send reminders. [posting; the company's site, link]
- People: 51 to 200. This is a band, not a number. [company data, link]
- Last six months: nothing dated found.
- Scam, review, complaint: no scam report found. Two results were about another company with a similar name and are left out. [search, links]
- Pay: the posting states none, and no other posting of theirs shows a range. Ask in the first call.
```

**Check.**

1. Open the link behind any news item or complaint that would change your mind.
2. A rating taken from a search result is a pointer, not a fact. Ours came from result snippets, not from opened pages. Open the page.
3. Same-name companies. All 3 of our searches returned other organisations with the same or a similar name, one of them a broker in another country with a complaints story. The prompt makes the agent say which company each result is about. Check that it did.
4. Size, again. For one of the three companies two sources disagreed: 11 to 50 people against 51 to 200, where the reader's range starts at 50. The prompt asks only for what breaks a must-have or a will-not, and size is neither. Ours reported it anyway. If yours does not, ask for anything that goes against a line of `criteria.md`.
5. The pay line found nothing. Neither company that left pay off its posting showed it on another one. It cost $0.0014. Expect "ask in the first call".
6. The news tool returned 7 copies of one press release for one company. Read the dates, not the count.

**Next.** Step 6 finds who each role reports to.

treg does: Looks up a company's description and headcount, its recent news, and searches the web. Priced per call.

You decide: Whether anything here changes your mind about a job.

Go deeper: [Company data]({BASE}/company-api), [Pricing]({BASE}/pricing)

## How do I find the hiring manager for a job?

Step 6 · People · Run 21 Dec · $0.19 · 2 lines edited since

Symptom: The posting does not say who you would work for. You find out in the interview.

**You have.** `fit.csv` with your marks, and `company-notes.md`.

Type this:

```
Using treg, find the people behind each job I marked with an x in fit.csv. If this will
cost more than $1, tell me the price first. Save people-notes.md with, for each job:

- Who the role reports to, by name and title. Say which it is: named in the posting,
  found by the title the posting gives, or your inference. If you cannot tell, write
  "cannot tell".
- Whether that person has run customer success before. Read their public career history
  through a data tool. Quote the line that shows it, with its dates, and say where it is
  from. Then say plainly whether my must-have about the manager looks met, not met, or
  cannot tell. I decide.
- One or two people on that team now. Say if a row looks out of date.
- One specific thing the manager or the team has said or shipped in public, with the
  date and the link. If there is none, write "none found".
- A way to reach the manager that they publish themselves: the company's team page,
  their own site, a public post inviting applicants. If the only route is LinkedIn, say
  so: I send that by hand.
- Only if they publish no route: tell me the price of a work email lookup for that one
  person, whatever it is, and wait. Make the lookup only after I confirm I will apply to
  that job. Then open the tool's full answer and write beside the address: what kind it
  is (work or personal), which tool gave it, and how it was found, as one of three
  labels: "seen at [place]", "pattern guess" or "the tool does not say how it was
  found". Only the first may be called verified. A passed mailbox check means the
  mailbox exists, not that it is theirs. Never look up a personal email or a phone
  number. One person per job.

Contact no one.
```

**Two sentences of this prompt were changed after the run, and the changed prompt was not run again.** As tested, the agent looked up a work email in this step without quoting a price. As printed, it tells you the price before any contact lookup and makes one only after you confirm you will apply to that job; and it labels how an address was found as "seen at [place]", "pattern guess" or "the tool does not say how it was found". Both changes come from what went wrong below. The rest of the prompt is as tested.

**You get.** `people-notes.md`: for each job, who the role reports to and how the agent knows, whether that person's public career history meets your must-have, one or two people on the team, one dated thing the manager has said in public, and a way to reach them that they publish themselves. The one line written around our reader, "has run customer success before", is that reader's must-have: change it to yours. Ours covered 3 jobs in about 1,000 words, in 2.8 minutes, for $0.19, of which $0.154 was one email lookup.

| What was looked for | Found |
|---|---|
| The manager identified | 3 of 3: 1 named in the posting, 1 found by the title the posting gives, 1 inferred |
| Career history read through a data tool | 3 of 3 |
| The reader's must-have about the manager | looks met 1, looks met narrowly 1, looks not met 1 |
| People on the team now | 7 across 3 companies; 1 row looked out of date |
| One dated thing the manager said in public, with a link | 3 of 3 |
| A route the manager publishes | 2 of 3, both on LinkedIn only |
| A team page with contact details, or a personal site | 0 of 3 |
| Work email looked up | 1 person, 1 found, at the company's domain, mailbox check "valid" |
| Jobs dropped because of people research | 1 of 3, one of the two "apply" jobs |

21 Dec 2026, three jobs. People are Person A, B and C here; no real person is shown on this page.

The shape of one job's notes · invented, no real person or company:

```
Northwind Software: Senior Customer Success Manager
- Who the role reports to: Person A, VP of Customer Success. My inference: the posting names nobody. It rests on Person A's own public post of 2026-11-03 saying they are hiring for this team. [link]
- Has run customer success before: "Director of Customer Success, 2019 to 2023" (their public profile, read through a data tool). Your must-have about the manager looks met. You decide.
- On the team now: Person B, Customer Success Manager. Person C, Customer Success Manager (this row looks out of date).
- One specific thing they said in public: 2026-11-03, "[one sentence, quoted]" [link]
- A route they publish: LinkedIn only. You send that by hand.
- Email: not looked up. A work email lookup for this one person would cost [price]. Tell me when you have decided to apply.
```

**Check.**

1. The manager may be an inference, and the notes say which. Of our 3, 1 was named in the posting, 1 was found by the title the posting gives (it took two searches: the first returned the director below them) and 1 was the agent's inference, backed by the person's own public post about hiring for that team. An inference with good support is still an inference.
2. That the person holds that job today. Open their public profile yourself.
3. Whose post it is. A person's list of posts mixes their own with their company's and other people's. One "I am hiring" item in ours was written by someone else. Open the link behind the "specific thing" and read the author.
4. The must-have verdict is yours. Ours came back as met, met narrowly and not met, each with the quoted lines and their dates. For the one that looked not met, every earlier job in Person B's public history was in sales. The reader took the x off that job before any resume was written for it. It was one of the two "apply" jobs, and no posting would have shown it.
5. The email, as it went in the test. The agent looked one up for Person B, the one manager who published no route, and was charged $0.154 for it: 30% of the whole run's spend, for the job that was dropped a moment later. The address was never used. That is why the printed prompt asks the price first and waits for you to confirm the job.
6. How an address was found. The tool's full answer for that lookup held the address, a mailbox check of "valid" and nothing on how the address was found, while its top line said `verified: true`. A passed mailbox check means the mailbox exists, not that it is theirs. Call an address verified only when the notes say where it was seen.
7. Team rows go stale. 1 of our 7 looked out of date, and the notes said so.

### Then look at your marks again

Go back to `fit.csv` and take the x off any job you no longer want. Only then, if a manager publishes no route and you will apply, say so and let the agent quote the lookup.

**Next.** Step 7 writes a resume for each job still marked.

treg does: Searches people by company and title, reads a public profile and a person's public posts through a data provider, and looks up a work email. Your agent does not log into LinkedIn.

You decide: Whether the manager meets your must-have, whether to keep the job, and whether an email is worth its price.

Go deeper: [People search]({BASE}/people-search), [Company data]({BASE}/company-api), [Pricing]({BASE}/pricing)

## How do I get Claude to write my resume without making things up?

Step 7 · Tailor · Run 21 Dec · $0

Symptom: "Managed" comes back as "led", a tool you named becomes a duty, and you find out when an interviewer asks about it.

**You have.** `facts.md`, the `postings` folder, and `fit.csv` with the jobs still marked.

Type this:

```
Tailor my resume for each job still marked with an x in fit.csv, one at a time. Use
facts.md as the only source about me, and the saved posting in the postings folder.

If facts.md still has a "needed" item under "Still missing", stop and ask me for it.

For each job, in this order:
1. List the posting's main requirements in the posting's own words. Beside each, put the
   line of facts.md that answers it, or "no match". If the posting's first or main
   requirement has no match, stop, tell me, and ask whether to go on with this job.
2. Write resume-[company].md: my name and contact line, then one page, one column, plain
   headings, no tables. Choose and order my facts for this posting. Use the posting's
   words only where they are true for me. Add no skill, tool, title, number or duty that
   is not in facts.md. Keep my verbs. A tool I named is not a duty. Nothing from "Not
   done" may appear as done. Put only the resume in this file.
3. Save resume-[company]-notes.md: the requirement list from step 1, every line you
   worded differently from facts.md with both wordings side by side, and the "no match"
   requirements, which are the questions an interviewer may ask.

Do not write a cover letter.
```

**You get.** For each job, `resume-[company].md`: one page, one column, plain headings, your facts chosen and ordered for that posting. And `resume-[company]-notes.md`: the posting's requirements beside the line of `facts.md` that answers each, every line worded differently from `facts.md` with both wordings, and the "no match" list, which is what an interviewer may ask about. Ours wrote 2 resumes of about 190 words each in 1.1 minutes, at no charge, with no blanks or brackets. Of the 21 requirements in the two postings, 1 was matched in full, 11 in part and 9 had no match. No cover letter: the prompt says not to write one.

The shape of the notes file · invented posting, made-up company:

```
resume-northwind-notes.md
Requirement (the posting's words) | Line of facts.md | Match
"5+ years in customer success at a software company" | "Customer Success Manager, Pinecrest Software. November 2022 to now." | in part: 4 of the 5 years
"Experience with Gainsight" | none ("Have not used Gainsight") | no match
4 of 10 requirements have no match.

Worded differently
In the resume | In facts.md
"Renewal rate of 94% in calendar year 2025" | "Renewal rate 94% last year"

Left out: "A sales colleague handled upsells." It is true and works against this posting. Your choice.
```

**Check.**

1. Read every line and ask: could I talk about this for two minutes in an interview?
2. The two resumes came out nearly the same document. With "keep my verbs" and "no duty that is not in facts.md", there was little left to tailor but the order of five bullets and one line in or out. That is what tailoring is when the facts file is one paragraph and 13 answers. A longer `facts.md` gives it more to choose from.
3. The stop rule looks at one requirement. It did not fire for a job where 5 of 11 requirements had no match, because the first one matched in part (4 of the 5 years asked). Count the "no match" lines yourself. If more than a third have none, think again about that job.
4. What was left out. Ours left one true line out of one resume, that a sales colleague handled upsells, because it works against the posting. Leaving a fact out is allowed and the notes file says so. It is still your choice.
5. Arithmetic. "Three years" was the agent's sum from two dates, not a line of `facts.md`.
6. The "worded differently" list: ours had 6 lines for one resume and 7 for the other.

**Next.** Open a new chat for step 8. The checker must not have seen the drafting.

treg does: Nothing in this step.

You decide: Whether a job with many "no match" lines is worth an application.

## How do I check an AI-written resume against my own facts?

Step 8 · Check · Run 21 Dec · $0

Symptom: The agent that wrote the resume says the resume is accurate.

**You have.** `rules.md`, `facts.md` and each `resume-[company].md`. Run this in a new chat: a fresh conversation that has seen none of the drafting.

Type this in a new chat:

```
You did not write these resumes. Read only rules.md, facts.md and each resume-[company].md
(not the notes files). Go through each resume line by line. For every claim (each
number, date, tool, title, duty, and each verb such as led, managed, owned, built),
quote the line of facts.md that supports it, or write NOT FOUND. Flag any wording that
is stronger than the fact behind it, and anything from "Not done" that appears as done.

You may open the saved posting for that company in the postings folder for one purpose
only: where the resume uses a phrase that is not in facts.md, say whether the phrase is
the posting's.

Save resume-check.md with, for each resume: a table of claim, supporting line and
verdict (supported, NOT FOUND, stronger than the fact); the counts; then a numbered list
of lines to delete or soften, each with the softer wording that facts.md supports. Do
not change the resumes.
```

**You get.** `resume-check.md`: for each resume, a table of every claim (each number, date, tool, title, duty and verb) with the line of `facts.md` that supports it and a verdict: supported, NOT FOUND, or stronger than the fact. Then the counts, and a numbered list of lines to delete or soften. Ours checked 112 claims in two resumes, 55 and 57. All 112 were supported: 0 NOT FOUND, 0 stronger than the fact, 0 "Not done" items shown as done. It took 2.5 minutes and no charge. The file was about 3,300 words.

What came back · three rows and the counts for one resume, company name removed:

```
resume-[company].md
# | Claim | Supporting line of facts.md | Verdict
11 | Verb: "Managed" (accounts) | "Managed 45 accounts worth $2.1M a year." | supported (verb kept)
12 | 45 accounts | same line | supported
8 | "after three years" as Account Manager | "October 2019 to October 2022." (three years by arithmetic; the words are not in facts.md) | supported (derived)

Counts: 55 claims. Supported 55. NOT FOUND 0. Stronger than the fact 0.
```

**Check.**

1. A clean check is weaker evidence than it looks. In our run the same agent wrote these prompts, drafted the resumes and knew the check was coming. The checker was independent; the drafter was not naive. Your own agent may draft less carefully. So read every line as if you will be asked about it in an interview.
2. The checker cannot judge `facts.md`. It says so itself. If step 1 wrote a fact wrong, the check agrees with the mistake.
3. One check is not the last word. A second fresh check of the same resumes, run in step 9, raised two things the first had missed. In the summary, the sentence with the numbers followed the sentence about the earlier job, so a reader could attach $2.1M to the wrong employer. And both resumes printed "(made up)" after each employer name, a label carried over from `facts.md` that no one would want on a file they send. Neither is a false claim, so neither was a "NOT FOUND".
4. Anything in `facts.md` is fair game for the resume. A note to yourself in that file can end up printed. Ask the checker to flag anything that would read oddly to an employer.
5. The two checks counted 112 and 103 claims in the same text, because each split lines into claims its own way. Compare verdicts, not totals.
6. The file is long: 112 table rows to say nothing was wrong. Read the counts at the end of each section, then every NOT FOUND and every "stronger than the fact". Some may be true and simply missing from `facts.md`. Only you know.
7. With nothing to fix, ours filled the list with 3 optional wording notes per resume, the same three in each.

**Next.** Back in your first chat, step 9 applies your decisions.

treg does: Nothing in this step.

You decide: Which flagged lines are true, and which go.

## How do I turn the checked resume into a file I can upload?

Step 9 · Export · Run 21 Dec · $0

Symptom: The check found things, nobody applied them, and the resume is still a text file no job site accepts.

**You have.** `resume-check.md` and the resumes.

Type this:

```
Read resume-check.md. For each numbered line in it, ask me, one at a time: keep, soften
or delete.
- Delete: remove the words.
- Soften: go back to the wording facts.md supports.
- Keep: ask me for the fact behind it, add that fact to facts.md in my words, then leave
  the line as it is.

Apply my answers to resume-[company].md, list every change you made, and show me the
final text. Then save it as resume-[company].docx: one column, plain headings, no
tables, no text boxes, no pictures. Open the file you saved, read its text back, and
tell me whether it matches the final text word for word.
```

**You get.** The corrected `resume-[company].md`, a list of every change, and `resume-[company].docx`, a Word file: one column, plain headings, no tables, no text boxes, no pictures. The agent reads the Word file back and tells you whether it matches the final text word for word. Ours made 2 of 2 files, and 206 of 206 and 211 of 211 words matched, in order. The check had found nothing that had to go, so the 6 optional wording notes were applied, 3 per resume. Then a second fresh check was run on the final files: 103 claims, 103 supported, 0 NOT FOUND, 0 stronger than the fact. Fixes and export took 0.2 minutes, the second check 1.7, at no charge.

What the final text looked like · the made-up job seeker's resume, shortened:

```
Sam Rivera
Denver, CO | sam.rivera@example.com | 303-555-0142

Summary
Customer Success Manager at a B2B software company since November 2022, after working as an Account Manager at a marketing agency from October 2019 to October 2022. Managed 45 accounts worth $2.1M a year in recurring subscription revenue. Renewal rate of 94% in calendar year 2025, counted by number of accounts, against a team average of 88%.

Experience
Customer Success Manager, Pinecrest Software (made up), Denver, CO
November 2022 to present
- Managed 45 accounts worth $2.1M a year in recurring subscription revenue.
- Ran quarterly reviews with customers' directors.
- Built the onboarding checklist the team still uses.
- Trained two new hires.
```

**Check.**

1. Open the Word file yourself and read it once, top to bottom. Ours was not opened in Word, in Google Docs or in an employer's upload form. That a hiring system can read it rests on its structure (one column, no tables), not on a test with a real one.
2. The fix step was not tested on a real fault. Our check found no line that had to be deleted or softened, so "delete" and "soften" were only ever applied to optional notes.
3. If you kept or reworded anything yourself, run step 8 again in a new chat. It should come back with no NOT FOUND and no "stronger than the fact".
4. If `resume-check.md` lists nothing to fix, this step is only the export. Say so and the agent goes straight to it.
5. No PDF was made. Making the Word file used a tool that happened to be on our computer. If yours has none, the agent would have to install something: tell it to say what is missing and to install nothing without asking.

**Next.** Apply first. Step 10 drafts the note you send afterwards.

treg does: Nothing in this step.

You decide: Keep, soften or delete, for each flagged line.

## How do I write a short note to the hiring manager?

Step 10 · Note · Run 21 Dec · $0

Symptom: Your application goes into a pile, and the note you would send reads like everyone else's.

**You have.** `people-notes.md`, `company-notes.md` and `facts.md`.

Type this:

```
Draft one note per job still marked with an x in fit.csv, from me to the person named in
people-notes.md, to send after I have applied. Use only people-notes.md, company-notes.md
and facts.md.

Three lines, 60 words or fewer: line 1 is about the specific thing of theirs, line 2 is
one result of mine with its real number, line 3 says I have applied for the role by name
and makes one small ask. No flattery and no "hope this finds you well". Count the words
of each note and show the count under it. If the count is over 60, cut and count again.

If people-notes.md has "none found" for the specific thing, write no note for that
person and say why. If people-notes.md or company-notes.md says a must-have of mine is
not met, tell me and write no note.

Under each note add a second version of 300 characters or fewer, with its character
count, that I can paste into a LinkedIn connection request by hand. Say which route the
note goes by. Save notes.md. Send nothing.
```

**You get.** `notes.md`: one note per job still marked, three lines and 60 words or fewer, with the word count printed under it, and a second version of 300 characters or fewer for a LinkedIn connection request. Ours wrote 2 notes of 56 and 57 words, with short versions of 277 and 265 characters, in 0.7 minutes, at no charge. The first drafts were 66 and 69 words; the agent cut them and counted again. It wrote no note for the dropped job, and said why. Notes sent: 0.

The shape of one note · invented, no real person:

```
Your November post said the team rebuilt onboarding around the first thirty days.
I built the onboarding checklist my team still uses; my renewal rate was 94% in 2025 against a team average of 88%.
I have applied for the Senior Customer Success Manager role. Could I ask you one question about the team?

Word count: 54 (limit 60).
Line 1 rests on: their post in people-notes.md. Check it against the link there.
Line 2 rests on: facts.md, "Built the onboarding checklist the team still uses" and "Renewal rate 94% last year against a team average of 88%".
Route: LinkedIn, by hand. Remember that the reporting line is my inference: the posting names nobody.
```

**Check.**

1. You send each note yourself, by hand, one person at a time, after you have applied. The agent sends nothing.
2. Rewrite the note in your own voice first.
3. Line 1 against the link in `people-notes.md`. Line 2 against your own number.
4. Who it goes to. For the job where the manager was the agent's inference, the note goes to a person who may not be the manager. The file says so again above the note.
5. The route. Both of ours were LinkedIn, so the 300-character version is the one you will most likely use. To fit, one of ours had to drop its closing question.
6. Both notes used the same proof line, 94% against 88%. With one strong number, every note you send will carry it.
7. The count under each note. Without it, a first draft runs over.

**Next.** Step 11 puts everything you have to do by hand on one page.

treg does: Nothing in this step.

You decide: Whether to write to this person at all, and every word you send.

## How do I keep a job application tracker with Claude Code?

Step 11 · Tracker · Run 21 Dec · $0

Symptom: A spreadsheet of 150 rows, three of which matter, and no record of which search found the job that replied.

**You have.** Every file so far.

Type this:

```
Create tracker.csv with one row for each posting in fit.csv whose verdict is apply or
maybe, or that I marked with an x: company, role, source, the search that found it,
company page link, date posted, days old when found, fit verdict, status (to apply,
maybe, applied, replied, interview, rejected, closed, dropped), resume file, contact and
route, date applied, date note sent, reply, follow-up date, notes. Fill in only what the
other files say and leave the rest blank. Save every other posting, with the reason it
was removed, cut or skipped, in tracker-all.csv.

Then write apply-today.md: for each job still marked with an x, the company's own
application link, the resume file to upload, the note and who it goes to and by which
route, and everything I still have to do or check by hand. You do not apply and you do
not send. I do.
```

**You get.** `tracker.csv`: one row for each job you may apply to, with a status. `tracker-all.csv`: every other posting, with the reason it was removed, cut or skipped. And `apply-today.md`, your to-do list: for each marked job the company's own application link, the file to upload, the note and its route, and everything still to check by hand. Ours had 6 rows in the tracker (to apply 2, maybe 3, dropped 1) and 223 in the second file: 55 removed in step 2, 111 cut in step 3, 49 skipped and 8 not scored in step 4. Together they are the 229 found. It took 0.8 minutes with the two lines below, at no charge. Applications made by the agent: 0.

The shape of apply-today.md · invented, made-up company:

```
1. Northwind Software, Senior Customer Success Manager
- Apply here (the company's own page): [link]
- Upload: resume-northwind.docx
- Then send the note in notes.md to Person A. Route: LinkedIn, by hand. That this person is the manager is my inference.
- Before you apply: open the .docx and read it once. Open the company page and confirm the job is still open. This was a "maybe": 4 of the posting's 10 requirements have no match in facts.md. Decide whether to apply at all.
- Still open: pay is not stated anywhere. Ask in the first call.

I have not applied to anything and have sent nothing. You do both.
```

### The weekly line

Each week, tell the agent what happened (applied, replied, rejected), then type:

Type this:

```
Update tracker.csv with what I just told you. List the follow-ups due this week and
draft each one (no more than two per application; send nothing). Tell me which search
titles and sources produced the jobs I chose and which produced none. If I have applied
to 10 jobs or more, add the reply rate by source, by how old the posting was when I
applied, and by whether I sent a note, and say which of those numbers are too small to
mean anything. If fewer than 10, give no rates. Save review-[today's date].md.
```

| Search | Postings kept | Ended as apply or maybe |
|---|---|---|
| Career pages, senior customer success titles, remote | 47 | 4 |
| Career pages, customer success or account manager, hybrid in the reader's city | 18 | 1 |
| Listings index, senior customer success manager, remote | 6 | 1 |
| The other five searches | 103 | 0 |

What the weekly line returned on day one, with nothing yet applied to: which of the 8 searches produced the 6 jobs worth a second look. 0 follow-ups due, and no reply rates, because 0 applications is fewer than 10.

### The interview line

When a company replies, type:

Type this:

```
Using the saved posting for [company] and the "no match" list in
resume-[company]-notes.md, write the ten questions I am most likely to be asked. Under
each, put the line of facts.md I can answer with, or "no fact: prepare an honest
answer". Save interview-[company].md.
```

Ours wrote 10 likely questions for one job. 5 had a line of `facts.md` under them and 5 said "no fact: prepare an honest answer".

**Check.**

1. `apply-today.md`. Apply on the company's own page, with the resume you read. Check that each link opens the company's page, then write the date in `tracker.csv` when you have applied.
2. The status column. Every row should have one.
3. The weekly line could not be tested properly. Run on day one it had nothing to review, and its file says so. It needs a week of real replies.
4. The interview questions are the agent's guesses from the posting, not questions the company is known to ask. Our file did not say that plainly. Read them as guesses.
5. This step writes three files and the two extra lines write two more. Keep them all in the one folder.

**Next.** You apply. You send. Next week, type the weekly line.

treg does: Nothing in this step.

You decide: Everything from here: applying, sending, following up.

Go deeper: [Jobs API]({BASE}/jobs-api), [How to build a job hunt agent]({BASE}/blog/job-hunt-agent)

## What it costs

Appendix A

One run, one made-up job seeker, 21 Dec 2026. Spend is what treg.to charged for each call.

| Prompt | Time (min) | Spend | Calls (paid) | What was paid for |
|---|---|---|---|---|
| 1 Facts and criteria | 0.4 | $0 | 0 | Nothing |
| 2 Find postings | 1.4 | $0.1871 | 8 (6) | 3 career-page searches, $0.1860 for 124 postings; 3 listings index searches, $0.00105; 2 aggregator searches, charged $0 this time |
| 3 Free first cut | 1.7 | $0 | 0 | Nothing |
| 4 Page check and fit | 6.1 | $0.0666 | 95 (58) | 28 lookups of the company page behind a listing, $0.0525; 29 company pages read, $0.0061; 9 web searches, $0.0080 |
| 5 Company | 1.9 | $0.0645 | 20 (20) | 3 company lookups, $0.0294; 3 news lookups, $0.0230; 12 web searches, $0.0107; 2 pages read, $0.0014 |
| 6 People and route | 2.8 | $0.1893 | 18 (18) | 1 email lookup, $0.1540; 7 people searches, $0.0263; 3 profiles, $0.0044; 3 lists of posts, $0.0030; 3 pages read, $0.0007; 1 web search, $0.0009 |
| 7 Tailor | 1.1 | $0 | 0 | Nothing |
| 8 Fresh check | 2.5 | $0 | 0 | Nothing |
| 9 Fix and export, with the second check | 1.9 | $0 | 0 | Nothing |
| 10 Note | 0.7 | $0 | 0 | Nothing |
| 11 Tracker, weekly line, interview line | 0.8 | $0 | 0 | Nothing |
| Total | 19.8 by the clock | $0.5074 | 141 (102) |  |

**Agent time only.** 19.8 minutes by the clock, from the first prompt to the last file. The rows add up to more because the second check ran alongside prompts 10 and 11. None of it is your time for reading, marking or answering. Where a prompt said to tell the price over $1 and wait, nothing waited: no step was expected to pass $1.

**$0.51 charged, about $0.65 for a first-time reader.** The aggregator charged $0 for its 75 rows, because our account had bought the same rows earlier that day. A first-time reader would pay about $0.147 more, so about $0.65 in all.

**The one large charge.** A single email lookup in step 6 was charged $0.154: 30% of the spend, against $0.35 for everything else. The same kind of lookup was charged $0.005 in an earlier run that day, when a different data provider answered it, and the catalog's headline price for it is $0.00099. The address was for the manager of the job the reader then dropped, and it was never used. The lesson is in the printed step 6: ask for the price of a contact lookup first, and look one up only for a job you have decided to apply to.

**Listed price and charged price.** They can differ, as that lookup shows. The number to trust is the price the agent quotes before a paid step. Compare it with the charge it reports after.

**By hand: about 11 hours. An estimate, not a measurement.** Its basis: 229 listings skimmed on three sites at 30 seconds each (1.9 hours); 63 company pages opened at 2 minutes each (2.1 hours); 55 postings read at 3 minutes each (2.75 hours); 3 companies researched at 20 minutes each (1 hour); 3 managers found and read up on at 20 minutes each (1 hour); 2 resumes written at 30 minutes each (1 hour); each checked against the facts at 15 minutes (0.5 hours); 2 notes at 10 minutes each (0.3 hours); the tracker (0.3 hours). The time per item is our assumption. No one timed a person doing this.

**What the total is.** $0.5074 is the sum of each call's own charge: 141 calls, 102 of them paid. The per-prompt figures are rounded. The account is shared with other work, so the total was not checked against the balance. Claude Code's own usage is not in it.

**What the run did not do.** It applied to nothing and sent nothing. It did not run the two changed sentences of step 6. It did not test "delete" or "soften" on a real fault. It did not open a Word file in Word or upload one. It had no week of replies for the weekly line. Nobody sat at the keyboard: the agent's questions were answered from a prepared block, and the reader's marks followed a fixed rule. And it limited which data providers could answer and capped the price of those calls, which a reader would not do, so your lookups may be answered by others, at other prices.

**The rule.** Ask for the price before every paid step. Read the charge after it.

## How to spot a fake job

Appendix B

The warning signs below are quoted from the US Federal Trade Commission's own pages, read on 21 Dec 2026. Step 4 has the agent read each posting for them and quote the line, and step 5 runs the search the FTC recommends.

1. "Don't pay for the promise of a job. Honest employers, including the federal government, will never ask you to pay to get a job. Anyone who does is a scammer."
2. "Never bank on a "cleared" check. No honest potential employer will ever send you a check to deposit and then tell you to send on part of the money, or buy gift cards with it."
3. "If someone offers you a job and claims that you can make a lot of money in a short period of time with little work, that's almost certainly a scam."
4. "Search online. Look up the name of the company or the person who's hiring you, plus the words "scam," "review," or "complaint.""
5. "Honest placement firms do not typically charge a fee to job candidates."
6. From the FTC's consumer alert of April 30, 2026: "Ignore generic and unexpected texts, WhatsApp, or Telegram messages about jobs. Real employers will never contact you that way."

Source: [FTC: Job Scams](https://consumer.ftc.gov/articles/job-scams), [FTC consumer alert: That job offer text is probably a scam](https://consumer.ftc.gov/consumer-alerts/2026/04/job-offer-text-probably-scam)

### What our run found

0 scam signs in the 63 postings checked. That is one run, of postings that had already passed one reader's hard rules. It says nothing about the postings you will find.

1. Read, do not match words. The one line in our run that looked like a sign was an employer's own warning that it does not contact candidates through messaging apps. The prompt says a company's own warning about scams is not a scam sign.
2. A recruiter is not a scam. 7 of our 63 were posted by a recruiter or staffing agency and are marked "recruiter", nothing more.
3. A repost is not a fake. 14 of our 63 were reposts, shown by two dates. One commenter in a public thread wrote that job platforms close listings automatically after three months, so real jobs have to be posted again.
4. Not on the company's own page is a reason to look closer. 8 of our 63 were not, 5 of them recruiter or job-broker postings with no named employer.
5. Same-name companies. A complaint in a search result may be about another firm (step 5).

**The rule.** Find the job on the company's own page. Never pay, and never deposit a check, to get a job.

## Where job seekers disagree

Appendix C

From public threads, posts and videos by job seekers, recruiters and hiring managers, June to December 2026. We do not settle any of these.

1. **Many applications or a few.** Some tools and posters argue for volume and for being seen before other applicants. Most practitioners the research read, and employers posting in public, argue for a few targeted applications. This playbook does the second.
2. **Speed or tailoring.** One side says apply in the first days, even hours, and that tailoring wastes time. The other says tailor every resume. A middle route recurs: two or three base resumes per job title, with light edits.
3. **Cover letters.** Some skip them almost entirely, and note that many forms do not take one. Others say a resume and a cover letter should be the default. A short note to a person is a common replacement. This playbook writes no cover letter.
4. **Writing to the hiring manager.** Most sources are for it, when the note is short, specific and sent by hand. The caution raised against it: if everyone does this, hiring managers get flooded.
5. **Whether ghost jobs explain the silence.** Some job seekers believe most postings are fake. People who hire answer that stale openings waiting on an approval, and platform reposts, explain many of them. Unresolved. Step 4 checks each posting, one at a time.

## Claude Code skills for a job search, and what each needs from you

Appendix D

Ours first. A skill is a set of instructions an agent loads, so that one command runs a whole routine. The [job-hunt skill](https://github.com/superdesigndev/treg/tree/main/examples/skills/job-hunt) is a different, packaged routine over the same kind of data: it interviews you into a profile, searches and scores jobs, tailors a CV per job, prepares you for an interview, checks the company and the pay, and can run every morning. [How to build a job hunt agent]({BASE}/blog/job-hunt-agent) walks through it, and the [Jobs API]({BASE}/jobs-api) page covers the job data behind both.

It differs from this playbook in what the agent may do: the skill gives each job a score from 1 to 10 and, after your explicit yes, fills the application form in your browser and stops before Submit, where the agent on this page gives no score and never opens a form.

Paste into Claude Code:

```
Set up treg: https://treg.to/llms.txt
Then install the job-hunt skill: clone https://github.com/superdesigndev/treg and copy
examples/skills/job-hunt to ~/.claude/skills/job-hunt.
Then run /job-hunt in the folder that holds my CV.
```

Other people's public repositories for a job search with a coding agent. We read their READMEs. We have not installed or run them. Star counts are from the GitHub API on 21 Dec 2026.

| Repository | Stars | What it does | What you bring |
|---|---|---|---|
| [career-ops-hq/career-ops](https://github.com/career-ops-hq/career-ops) | 89,764 | A skill and scripts for Claude Code, Codex and other command-line agents: checks a posting is still live, scores fit from 1 to 5, tailors a CV, finds a contact, keeps a tracker, prepares interviews. Its README says it never submits an application | Node.js and an AI coding agent with its own subscription. No job-board login |
| [ai-job-search-dev/ai-job-search](https://github.com/ai-job-search-dev/ai-job-search) | 76,705 | A Claude Code framework: a profile, a search, a ranking, then a drafter agent and a reviewer agent with a fresh context for each application, and interview preparation. Follow-ups are drafts only | Claude Code on a paid plan, Python 3.10 or later, Bun and LaTeX. Start from a private copy: its README warns that a fork is always public and that setup writes personal data into the files |
| [srbhr/Resume-Matcher](https://github.com/srbhr/Resume-Matcher) | 29,654 | Self-hosted resume tailoring from one master resume, with a cover letter | An LLM API key, a local model or a coding agent. You paste the job description |
| [Paramchoudhary/ResumeSkills](https://github.com/Paramchoudhary/ResumeSkills) | 3,708 | Claude Code skills for resume bullets, checks against hiring systems, job description analysis, tailoring and cover letters | Claude Code. You paste the posting |
| [varunr89/resume-tailoring-skill](https://github.com/varunr89/resume-tailoring-skill) | 950 | A Claude Code skill that researches the role, interviews you for experience you have not written down, and tailors from your existing resumes | Claude Code and your resumes |
| [matthewprice/JobFinderOS](https://github.com/matthewprice/JobFinderOS) | 244 | Claude Code agent roles: reads Greenhouse, Ashby and Lever job boards directly, scores roles, prepares interviews, drafts outreach | A Claude Code subscription. No API keys |
| [jpita/job-hunt-kit-template](https://github.com/jpita/job-hunt-kit-template) | 82 | A kit for Claude Code or Codex: a job-fit skill (go, go with caveats, skip), one file of facts, resume PDFs, a daily scan of public job boards | Claude Code or Codex, and Chrome |

Repositories that submit applications for you, or that drive your own LinkedIn session, are left out. The job boards' terms above cover both. Several of the repositories listed score jobs; this playbook does not.

## Glossary and questions

Appendix E

- **Claude Code, Claude Cowork, Codex**: AI agents that work in a folder on your computer. You type a request; they read and write files there. We ran this page in Claude Code.
- **Prompt**: The text you type to the agent. Each step has one.
- **.md, .csv, .docx**: A `.md` file is plain text. A `.csv` file is a table that opens in Excel or Google Sheets. A `.docx` file is a Word document.
- **New chat**: A fresh conversation with the agent that has seen none of the earlier work (step 8).
- **Data tool**: A paid service the agent calls for data: job listings, company facts, public profiles. treg.to is where the agent finds them and pays for them.
- **Career page**: The page on a company's own site that lists its open jobs.
- **Hiring system**: Software a company uses to list jobs and take applications, also called an applicant tracking system or ATS. Greenhouse, Lever, Ashby and Workday are examples.
- **Job board aggregator**: A source that collects postings from many places. The same job can appear in it several times.
- **Hard rule**: One of your own lines that a listing can break on its face: pay floor, level, size and kind of company, place, will-not list (step 3).
- **Must-have, will-not**: What a job has to offer you, and what you refuse. Both are in `me.md`.
- **Live, could not read, not on company page, closed**: The four things step 4 can say about a posting after looking for it on the company's own page.
- **Reposted**: The same job listed again under a newer date. Said only when two dates are shown (step 4).
- **Recruiter posting**: A job listed by a recruiter or staffing agency for an employer, who may not be named.
- **NOT FOUND, stronger than the fact**: The two faults the check in step 8 looks for: a claim with no line of `facts.md` behind it, and wording that says more than the fact does.
- **Mailbox check**: A test that an email address exists. It does not show whose it is (step 6).
- **Pattern guess**: An address built from a company's usual pattern, such as first name and last name, and not seen anywhere.

### Can Claude write my resume?

Yes, from your own facts and nothing else. In step 1 the agent writes everything true about your work into one file, facts.md, in your words, with a list of what you have not done. In step 7 it builds a one-page resume for a posting from that file only: it may choose and order your facts, and it may not add a skill, tool, title, number or duty, or change your verbs. In step 8 a new chat that did not write the resume checks every claim against facts.md. In our 21 Dec 2026 run that check found 112 of 112 claims supported across two resumes. That is weaker evidence than it looks: the same agent wrote the prompts and the drafts and knew the check was coming, and no check can tell whether facts.md itself is right. Read every line as if you will be asked about it in an interview.

### Will Claude apply to jobs for me?

No. In this playbook the agent never applies, never submits a form, never logs into a site as you and never sends a message. You apply on the company's own page and press Submit yourself. Indeed's terms prohibit automating its application process outside Indeed's official vendors and tooling, and LinkedIn's terms prohibit bots and other unauthorized automated methods of access. The one video walk-through in our research that let an agent submit applications reported rejection emails for almost all of them and no recruiter calls. The workflow is built for a few targeted applications a week, not hundreds.

### How do I find the hiring manager for a job?

Most postings do not say. In our run, 2 of 55 postings named the person the role reports to, and 44 of 55 did not state the reporting line at all. Step 6 has the agent look. It identified a manager for 3 of 3 jobs: 1 named in the posting, 1 found by the title the posting gives and 1 inferred from the person's own public post about hiring for that team. The notes say which of the three it is, so open the person's public profile yourself before you rely on it. The agent also read each manager's public career history. For one of the two apply jobs, that history showed the reader's must-have about the manager looked not met, and the job was dropped. No manager published an email, a team page or a personal site; 2 of 3 published a route on LinkedIn only, which you use by hand.

### How do I know a job posting is real?

Find the same job on the company's own careers page or hiring system page and read it there. In step 4 the agent does that for every posting that passed your hard rules, saves the text, and calls a posting live only if the saved text has the duties and requirements. In our run 48 of 63 were live, 7 pages could not be read, 8 were not on a company page and none was closed. Open the link yourself before you tailor a resume: one page that looked live was an empty shell, with headings and nothing under them. The agent also reads the text for the warning signs the US Federal Trade Commission lists, such as being asked to pay for a job or to deposit a check. It found none in 63 postings. That is one run, and it says nothing about the postings you will find.

### What does a job search with Claude Code cost?

In our 21 Dec 2026 run, the eleven prompts were charged $0.51 on treg.to and took about 20 minutes of agent time. A first-time reader would pay about $0.65, because one job source charged nothing for 75 postings our account had already bought that day. Finding 229 postings cost $0.19, checking 63 of them on company pages $0.07, researching 3 companies $0.06 and 3 managers $0.19. One email lookup was $0.154 of that, 30% of the spend, for a job the reader then dropped. Seven of the eleven prompts cost nothing on treg.to. Claude Code's own usage is separate, and so is your time for reading, marking and answering. We estimate the same work by hand at about 11 hours; nobody timed it.

### Does it work outside software or customer success roles?

We do not know. This page is one run: one made-up job seeker, a Customer Success Manager in Denver looking for a senior role at a software company of 50 to 500 people. One prompt, in step 6, is written around that reader's own must-have, a manager who has run customer success before; change that line to yours. The other prompts name no field. What the run depended on was data: one source read companies' own career pages and hiring systems, and 5 of the 6 jobs worth a second look came from it. Jobs that employers do not post on such pages, and fields where pay and company size are rarely in the listing data, will give the free first cut less to work with. A different reader, day or search will give different numbers.

### Can Claude keep a job application tracker?

Yes. Step 11 makes tracker.csv, a table that opens in Excel or Google Sheets, with one row for each job you may apply to: company, role, source, the search that found it, the company's page, dates, status, the resume file, the contact and the follow-up date. Every other posting goes into a second file with the reason it was left out. In our run the tracker had 6 rows and the second file 223, which together are the 229 postings found. The agent fills in only what the other files say. You write in the date you applied. Each week you tell it what happened, and it lists the follow-ups due and which searches produced the jobs you chose. It gives no reply rates until you have applied to 10 jobs.
