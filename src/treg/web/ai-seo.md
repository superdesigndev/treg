# The AI SEO playbook (2026), with Claude Code

Twelve steps for a marketer who does not know where to start. Each step is a prompt to type, what comes back, what to check and what to do next. Every step was typed as written into Claude Code in November 2026. The page: {BASE}/ai-seo

## How do you do SEO with Claude Code?

To do SEO with Claude Code, you describe each job in a prompt and the agent does the work in a folder on your computer: it reads your Search Console, checks that Google and AI search can read your site, pulls real keyword volumes, finds what competitors rank for, asks ChatGPT what it recommends, and writes a brief, a draft, a refresh plan and internal links. Every step ends in a file you read and approve. Nothing is published for you. This playbook is the twelve prompts, in order, with what came back when we ran them on our own site.

## Where to start (symptoms and steps)

- You do not know where to start, or what you rank for today. Go to step 1
- You are not sure Google or ChatGPT can read your site at all. Go to step 2
- Claude gives you keyword numbers and you cannot tell if they are real. Go to steps 3, 4
- You are told to get cited by AI and nobody can say how to measure it. Go to step 5
- You publish AI drafts and they read like everyone else&rsquo;s. Go to steps 6, 7
- Pages that used to bring clicks are fading. Go to step 8
- New pages sit alone with nothing linking to them. Go to step 9
- You are afraid an agent will change the live site and break it. Go to step 10
- You change ten things at once and never learn what worked. Go to step 11
- The site is clean and traffic still does not move. Go to step 12

## How do I start doing SEO with Claude Code?

1. Add your site to Google Search Console if it is not there yet.
2. Install Claude Code and open it in an empty folder.
3. Set up treg.to: paste `set up treg - https://treg.to/llms.txt` into Claude Code. A new verified account gets $1.00 of credit, once.
4. Connect Search Console: "Using treg, connect my Google Search Console. Give me the link to approve, then list the sites you can read."
5. Save `site.md`:

```
Site: [your site address]
Brand: [the name people search for]
What: [what you sell, in one line]
Who it is for: [who, and when they need it]
Topic: [the one subject you want to be found for first]
Best for: [the one case where you are the right answer]
Competitors: [three sites, or "I don't know"]
```

The example is our own site, treg.to. We print no figures from our own Search Console. Other sites are shown as Site A, B and C.

This playbook cannot make a site rank. It shows what you rank for, fixes what is on the page and drafts what is missing.

## How do I see what my site already ranks for?

Step 1 · Baseline · Run 27 Nov · free

Symptom: You do not know what you rank for, so every idea feels equally urgent.

You have: site.md from the start page, and Search Console connected.

Type this:

```
Read site.md. Using treg, read Search Console for my site, last 3 months. Save baseline.md:
clicks, impressions, click rate and average position; the top 25 queries and the top 25
pages by clicks; the split between queries that contain my brand and those that do not.
Then save striking.csv: queries at positions 5 to 20 with at least 100 impressions,
sorted by impressions, with the page that ranks. Use only numbers from Search Console.
Change nothing.
```

You get: baseline.md and striking.csv, in about two minutes, free. These are our own Search Console figures, so we print the shape and not the numbers.

Check:

- The brand split. If nearly every click contains your brand name, Google is not yet bringing you strangers. That was true for us.
- The withheld row. Search Console hides rare queries, so the brand and non-brand rows will not add up to the total.
- Junk queries. Ours had a pasted spreadsheet header and a forum name. Delete them before you read the list.
- Compare clicks, not impressions, across 27 Apr 2026. Google misreported impressions for almost a year before that date.

Next: Keep both files. striking.csv is your first work queue: pages already near page one.

treg does: Reads Search Console on your own Google account. Those calls are free.

You decide: The band. Positions 5 to 20 is our choice. Practitioners use anything from 4 to 20 up to 10 to 30.

## Can Google and AI search read my site?

Step 2 · Can it be read · Run 27 Nov · free

Symptom: You write and nothing is indexed, or you are not sure ChatGPT can see the site at all.

You have: baseline.md from step 1.

Type this:

```
Read site.md and baseline.md. Check whether Google and AI search can read my site. Read
robots.txt and the sitemap. For each of Googlebot, Bingbot, OAI-SearchBot, Claude-SearchBot
and PerplexityBot say allowed or blocked. Using treg, inspect my top 10 pages from
baseline.md in Search Console: indexed or not, and why. Fetch each of those pages as served
and check the title, the h1, the canonical and noindex. Save audit.md: at most ten fixes,
ranked, each with its evidence. Fix nothing.
```

Then: "Read audit.md. Four more checks, added to audit.md under a new heading. One: does any Disallow line in robots.txt cover a folder of pages I want found? Two: do any of my top 10 pages carry nosnippet, data-nosnippet or max-snippet? Three: can each of the top 10 be reached from the home page in three clicks or fewer, and are there broken links on the way? Four: is there an About page that says who runs the site, and does each article name its author? Fix nothing."

You get: audit.md: who can read the site, and ten fixes at most. Ours took six minutes and cost nothing; the four extra checks took four more.

Check:

- The search bots, not the training bots. OAI-SearchBot, Claude-SearchBot and PerplexityBot decide whether you can be cited. GPTBot and ClaudeBot are for training.
- The audit fetched pages from your computer. Only Googlebot is confirmed from Google’s side, by Search Console. A firewall can still block the others.
- If your site sits behind Cloudflare, open its AI bot settings. It can add lines to robots.txt that you did not write.
- A live test. Ask ChatGPT, with web search, to open one of your pages and quote its headline. On 7 Dec it opened ours in three runs of three. A pass shows that a reader’s request gets through. It does not show that the search bot has stored the page.
- The words must be in the page before any script runs. Ours were. The headline is split across tags, so a plain search of the HTML for it found nothing: strip the tags before you look.
- In Search Console, open Settings and look at “Search generative AI”. It must say included. Claude cannot read this setting.
- Ten fixes, ranked. Ask for a longer list and you get a hundred small ones and fix none.

Skip these. Google’s own pages say Search ignores llms.txt, needs no special schema for AI features, and does not want content cut into small pieces for AI. The FAQ rich result ended in May 2026. Several popular SEO skills still recommend them.

Next: Fix the top three yourself, or hand them to your developer. Then go on.

treg does: Inspects pages in Search Console on your own account, free. Claude Code reads the pages itself.

You decide: Which fixes are worth doing. A clean audit does not bring traffic on its own.

## How do I do keyword research with real numbers?

Step 3 · Keywords · Run 27 Nov · $0.23

Symptom: Claude gives you search volumes with confidence, and you cannot tell which are invented.

You have: site.md and striking.csv.

Type this:

```
Read site.md and striking.csv. Using treg, find keywords for my topic. Start from the
queries in striking.csv and add related keywords from a keyword data provider. Get US
monthly volume and difficulty for each, and name the provider. Never estimate a number.
Then get the Google US results for the 30 with the most volume, save them as serps.json,
and group keywords that share three or more of the same top-ten pages. Save keywords.csv:
keyword, volume, difficulty, group, and my page if I rank. Cap $0.50.
```

You get: keywords.csv and serps.json. Ours had 292 keywords and 30 sets of results, in four and a half minutes, for $0.23.

Check:

- The provider is named and no number is estimated. A blank difficulty is honest. A round guess is not.
- The result links are real pages. Our first pull returned Google redirect links, so no two keywords shared a page. Claude noticed, said so, and pulled again from a second provider.
- Volumes in a group do not add up. Close spellings share one number.
- Your striking list may not match your topic. Ours did not, so Claude started from the topic and said so.

Next: Step 4 uses serps.json to find who you are up against.

treg does: Keyword volume and difficulty, and Google results, from several providers through one account.

You decide: The topic. One subject you can honestly be the best answer for.

## How do I find what competitors rank for and I do not?

Step 4 · Competitors · Run 27 Nov · $0.10

Symptom: You cannot name your search competitors. They are often not the companies you sell against.

You have: serps.json from step 3.

Type this:

```
Read site.md and serps.json. Name the five sites that appear most often in the top ten,
leaving out Google, Meta, YouTube, Reddit, LinkedIn and Wikipedia. For the top three, using
treg, get the keywords each ranks for in Google US, positions 1 to 20. Keep the ones about
my topic where my site is not in serps.json or striking.csv. Save gaps.csv: keyword,
volume, who ranks, their page. Then mark the ten I could honestly write about, given
site.md. Cap $0.50.
```

You get: gaps.csv. Ours had 146 keywords from three sites, with ten marked, in three minutes, for $0.10.

Check:

- Who the three are. A platform that ranks for its own brand is not a gap you can close. Swap it for the next site on the list.
- The same keyword can show two volumes. Ours showed 74,000 in one file and 90,500 in the other, from two endpoints of one provider. Both are estimates.
- “Could honestly write about” is the filter that matters. Ten is plenty.

One competitor in depth. When one site on the list keeps beating you, study it alone. REA for SEO ({BASE}/rea-seo) is our open-source skill for that: you name the company, and it splits its Google visits by keyword and by page, shows how those pages are built, checks which AI answers name it, and ends with the moves to copy. We ran it on Lovable on 2 Dec 2026. Its guides had gone from none in January to 87, and they brought an estimated fifth of its Google visits. Type: `Set up treg with {BASE}/llms.txt, then follow {BASE}/skills/rea-seo/SKILL.md to reverse engineer [competitor]'s SEO and AI answers.` It quotes each price before it spends and stops at $8 unless you change the cap.

Next: Step 6 picks one of the ten.

treg does: The keywords a domain ranks for, with position and volume.

You decide: Which gaps are yours. A keyword you rank for and cannot serve brings visitors who leave.

## How do I check what ChatGPT says when buyers ask?

Step 5 · AI answers · Run 27 Nov · $0.08

Symptom: You are told to get cited by AI. Nobody can tell you where you stand today.

You have: site.md.

Type this:

```
Read site.md. Write 10 questions a buyer of what I sell would ask ChatGPT. None may name
my brand. Using treg, ask each one to ChatGPT three times, US, with web search. Save
ai-answers.md: for each question, the brands named, the pages cited, and in how many of
the three runs my brand was named. Then list the ten pages cited most across all
questions. Cap $1.
```

Then: "Read site.md and ai-answers.md. Using treg, ask ChatGPT three times, US, with web search: what is my brand and who is it for? Use the brand and site in site.md. Add a section to ai-answers.md: what it said, anything wrong or out of date compared with site.md, and the page each wrong fact came from. Cap $0.05."

Then: "Read site.md and ai-answers.md. Using treg, ask each of the ten questions to ChatGPT once more, US, with web search, through a provider that returns the web searches ChatGPT ran. Save every search. Then get the Google US results for the five searches closest to what I sell, and say whether my site is in the top ten for each. Save searches.md: the search, the question it came from, who ranks first, and my position or "not there". For each one I am missing, name the page of mine that should cover it. Suggest no new pages. Cap $0.30."

You get: ai-answers.md. Ours held 30 answers, in 13 minutes, for $0.08. The brand check added three more for under a cent. The search check, run on 7 Dec, saved searches.md in seven minutes for $0.05.

Check:

- Three runs, not one. The same question names different brands each time. Count runs, not a single answer.
- Three runs is still a small sample. On 7 Dec we asked two of the ten questions 20 times each. The leaders held: at least four of the top five brands at 20 runs had already shown in three. The rest did not. One brand named in all 20 answers had shown in one of three, and four brands named in six to eight of 20 had not shown at all. For the two questions closest to a sale, ask 20 times and write “named in x of 20”. Ours cost $0.11.
- Read the questions before you trust the result. If they sound like your homepage, rewrite them.
- The cited pages are your to-do list. Most of ours were comparison lists on other sites.
- This is ChatGPT only. Engines disagree with each other. Google shows its own AI numbers in Search Console: impressions and, since 1 Dec 2026, clicks, by page. Queries appear only as groups, on the Insights page, and that card is still rolling out. Since 9 Dec 2026 your agent can read the by-page AI clicks and impressions through the Search Console API; we checked on 21 Dec that it works through treg.to. Still no queries.
- Cited, named and visited are three results. Your page in the sources is not your brand in the answer, and neither one is a visit. SE Ranking (https://www.youtube.com/watch?v=6yT7lke6rww) tracked a brand it had invented for six months: about 177,000 citations, and one recorded visit. Count each apart.
- One screenshot of one answer proves nothing, yours or anyone else’s. Ask for the before, and for three runs.
- Telling the chatbot it is wrong changes nothing for the next person. Fix the page it read.

The brand check. Asked by name, ChatGPT knew us in all three runs and described us the same way each time. Asked without the name, it never brought us up. One figure was out of date, and it came from another site’s article about us. A second figure looked wrong and was not: our own site.md was the stale one.

What moves it. No AI company publishes a formatting recipe for being cited. Google now documents how its AI answers pick and link sources, and says there is no special markup to add and no need to break content into small pieces. Google says AI search is still search. Practitioners who report progress say it came from other sites: comparison pages, directories and review listings that name you. Check the answer again after each change, or you will never know.

The searches behind the answer. ChatGPT turns a question into its own searches, and what those searches find shapes the answer. Ours ran 26 for the ten questions, two to four each: long strings of keywords that no person would type. We checked five on Google and were in the top ten for none. A Reddit thread ranked first for one of them. Three things to check. The first provider Claude tried returned an empty list of searches and the second returned them, so read searches.md before you trust it. Two providers gave different first pages for the same search, so a position is one reading. And a search you are missing goes into a page you already have, in step 8. Never a new page for each search: step 7 says why.

All four engines. This step asks ChatGPT only. If it never names you, find out whether that holds everywhere. The AEO workflow ({BASE}/aeo) is our open-source prompt for that: it starts from what buyers search, asks ChatGPT, Gemini, Perplexity and Google's AI Mode, and lists the sites their answers cite. It stops for your decision between steps, and its own cost card estimates about $0.31 a run.

Next: Keep the ten questions. You ask the same ten again in step 11.

treg does: Asks the live ChatGPT with web search and returns the answer and its citations, about $0.003 an answer.

You decide: The questions. They should be what a buyer asks, in a buyer’s words.

## How do I write a content brief from the live search results?

Step 6 · Brief · Run 27 Nov · $0.01

Symptom: You ask for an article and get the same article as everyone else.

You have: keywords.csv and gaps.csv.

Type this:

```
Read site.md, keywords.csv and gaps.csv. Pick one keyword group to write a page for and say
why in two lines. Using treg, read the top five Google results for its main keyword. Write
brief.md: who searches this and what they want; what every top page covers; what none of
them covers; a title; the headings; and the facts only I can supply, as questions to me.
Then stop.
```

You get: brief.md. Ours took three minutes and about half a cent, and ended with 13 questions for us.

Check:

- The pick. Small and exact beats large and vague. Change it if you disagree.
- What was read only in part. Ours said a forum thread came back without its comments.
- The ranking can differ by provider. Two providers gave different top fives; the brief says which it used.
- Answer the questions yourself. They are the part no other page has.

Next: Write your answers down. Step 7 needs them.

treg does: Reads a web page for a fraction of a cent.

You decide: The keyword, and what you have that the top five do not. The easiest is a fact only you hold: your price or terms, set beside the usual alternative, with the arithmetic shown.

## How do I draft a page without invented facts?

Step 7 · Draft · Run 27 Nov · $0

Symptom: The draft reads well and you cannot tell which sentences are true.

You have: brief.md and your answers to its questions.

Type this:

```
Read brief.md. My answers: [your answers to the brief's questions, in plain sentences].
Anything else: I do not know. Write draft.md from brief.md. Use only facts in site.md and
my answers. Where you need a fact you do not have, write [NEED: ...] and do not guess.
Answer the search in the first paragraph. Then list every sentence that contains a number,
for me to check.
```

You get: draft.md, with a marker wherever a fact is missing, and a list of every sentence with a number. Ours took a minute and a half.

Check:

- Every [NEED]. Fill it from what you know or delete the sentence. Do not let Claude fill it.
- Every number, against its source. Google calls this check critical before you publish, and includes the title and description.
- Does the first paragraph answer the search? If it does, leave the rest plain. No block of questions added for its own sake.
- Would you put your name on it? Then do: add who wrote it and why they know the subject. Google’s guidance names author and About pages as how it tells who is behind a page.
- A question block only for real questions the page has not answered, taken from your Search Console queries. No special markup is needed.

How many pages. One at a time. Google’s spam policy is about many pages made to rank and not to help, however they are made. Nobody we read could name a safe number, and people who published in bulk report pages dropping out of the index.

Next: Publish it the way you publish anything: your CMS, your review. Then step 9 links to it.

treg does: Nothing here. This step uses your own files.

You decide: Every claim. Your experience is the only part of the page a model could not have written.

## Which pages should I refresh, and how?

Step 8 · Refresh · Run 27 Nov · under $0.01

Symptom: A page that used to bring clicks is fading, and you find out months later.

You have: Search Console connected, and at least six months of data.

Type this:

```
Read site.md. Using treg, compare Search Console clicks by page for the last 3 months with
the 3 months before. List the ten pages whose clicks fell most, with the queries that fell.
For the first one, fetch the page as served and read the top three Google results for its
main query. Write refresh.md: what is out of date, what to add, a new title. Add only;
remove nothing. Do not edit the site.
```

You get: refresh.md: ten pages that lost clicks, and a plan for the first. Ours took three and a half minutes. The figures are our own, so we print none.

Check:

- Why it fell, before you rewrite. A spike ending, a holiday, a changed address or lost links are not fixed by new words.
- Add only. The worst story we read was an agent that replaced three live articles with stubs and reported success.
- The dates. Compare the fall with Google’s published list of ranking updates before you rewrite anything.
- A page that still ranks: leave it alone.
- Your own pages cited in ai-answers.md come first. Vendors that track citations report that cited pages were changed more recently than pages that only rank. Change what the page says, never only its date.
- No decay threshold is standard. “Fell most in clicks” is our choice.

Next: Make the edits yourself. Write the date and the page in log.md.

treg does: Reads Search Console on your own account, free, and the pages that rank now.

You decide: Whether the page is worth saving. Some should be left to fade.

## How do I add internal links with Claude Code?

Step 9 · Links · Run 27 Nov · $0

Symptom: New pages sit alone. Nothing on your site points to them.

You have: striking.csv, draft.md and a sitemap.

Type this:

```
Read site.md, striking.csv and draft.md. Read my sitemap. For the draft and for the top five
pages in striking.csv, suggest three internal links each: the page to link from, the
sentence to add there, and the anchor text. Use only pages that are in the sitemap, and
fetch each one to confirm it loads. Save links.md. Change nothing.
```

You get: links.md. Ours had 18 suggestions, each from a page that loads and does not link there yet, in four minutes.

Check:

- Each sentence reads naturally where it would sit. If not, skip that link.
- Pages that already target the same keyword. Two of your own pages competing help neither.
- Template pages. A sentence added to one may have to go into the template.

Next: Add the links yourself. Then step 10.

treg does: Nothing here. Claude Code reads your sitemap and pages itself.

You decide: Which links to add. A few that help a reader, not a link in every paragraph.

## How do I publish safely and check that Google indexed it?

Step 10 · Publish · Run 30 Nov · $0

Symptom: You are afraid an agent will change the live site, or the new page never shows up in Google.

You have: A page you have published yourself, and draft.md.

Type this:

```
Using treg, inspect [the new page address] in Search Console. Is it indexed? If not, give
Google's reason. Check that the page is in my sitemap and that the pages in links.md now
link to it. Fetch the live page and confirm that the title and the first paragraph match
draft.md. List any placeholder text, example.com links or buttons that go nowhere. Change
nothing.
```

You get: A yes or no on indexing, with Google’s reason, and a check that what is live is what you approved. Ours took two minutes, on a page we had published eleven days before.

Check:

- Ask Claude to check the served page, not its own report of what it did.
- Not indexed after a few days is normal. A sitemap does not make Google index a page.
- To ask Google to look, use Request indexing in Search Console, by hand. Google’s Indexing API is only for job postings and livestreams.
- Search for the page’s address on Bing as well. Step 2 checked that Bingbot is allowed; this checks that it came.
- IndexNow tells Bing and others about a new page. Google does not take part.
- Before you publish, search the page’s keyword signed out and save what Google’s AI answer says and links to, with the date. Do the same a week after. Without the first one you cannot say anything changed.

Who publishes. You do. Let the agent read anything and write only files. If you let it edit the site, have it open a change for you to review, and never let it merge its own work.

Next: Write the page and the date in log.md.

treg does: Checks a page’s index status in Search Console on your own account, free.

You decide: When it goes live, and what the agent may touch.

## What should I do every week?

Step 11 · Weekly · Run 30 Nov · $0

Symptom: You change ten things at once, then cannot say which one worked.

You have: baseline.md, ai-answers.md and log.md.

Type this:

```
Read log.md. For each change older than 28 days, using treg, compare Search Console clicks
and position for that page in the 28 days before and after. Write one line each: better,
worse or no change. Then pull striking.csv again and name the one page to work on this
week. Once a month, ask the ten questions in ai-answers.md again and show what changed.
```

You get: One line per past change, and one page to work on. Ours took three minutes, over six changes from October.

Check:

- 28 days is our choice. Practitioners wait from one week to two months, and during a Google update the numbers move on their own. Google ran a core update from 2 to 18 Dec 2026 and a spam update on 8 and 9 Dec, and has announced another core update for January 2027. Google’s own advice is to wait at least a full week after a core update completes before you read your numbers.
- One change a week on one page. Then the log means something.
- A verdict against the whole site, not only the page. Ours: a page that held steady while the site grew had lost ground.
- New pages have no before. Note their first 28 days and compare the next 28.
- Sales and signups per landing page, not impressions. Impressions at position 60 are not progress, and Google’s own advice for AI search is to measure what visitors do.
- Three AI numbers, kept apart: your page cited, your brand named, and visits. Search Console now shows the clicks from Google’s AI answers by page.
- For each question that still does not name you, say what is missing: a page (steps 6 and 7), a mention on a page the answer cites (step 12), or a wrong fact (the brand check in step 5).
- Ask new customers how they found you, with “an AI assistant” as one of the answers. No report shows it.
- If nothing moves after the page work is done, the gap is reputation: other sites that mention you. Step 12 is where that starts.

Next: Back to step 6 or step 8 with this week’s page. Once a month, step 12.

treg does: The same free Search Console calls as step 1, and the same ChatGPT check as step 5. treg.to does not schedule; you or your agent start it.

You decide: What counts as better. Decide before you look.

## How do I get other sites to mention me?

Step 12 · Mentions · Run 30 Nov · $0

Symptom: The site is clean, the pages are written, and traffic still does not move.

You have: ai-answers.md from step 5, and searches.md if you ran its search check.

Type this:

```
Read site.md and ai-answers.md. Take the ten pages cited most. Fetch each one. For each say:
what kind of page it is, who runs it, whether it names my brand, and how a company gets
added (a form, an editor's address, or not possible). Save mentions.md. Then draft a short
pitch for the three I could most honestly ask, using only facts in site.md, with
[NEED: ...] where a fact is missing. Use my brand name or site address as the link text,
never a keyword. Send nothing.
```

You get: mentions.md: the ten pages ChatGPT leans on, how to get onto each, and three draft pitches. Ours took three minutes.

Check:

- Who runs each list. Ours were all competitors’ own blogs. Look for independent lists, directories and review sites too.
- Which pages to ask first: one cited in two or more runs, and a review before a “best” list. In SE Ranking’s six-month test (https://www.youtube.com/watch?v=6yT7lke6rww), answers that cited a list named the brand 14% of the time, and answers that cited a review about 42%.
- Two cited pages for one question, not one. In the same test the brand was named in 16% of answers that cited an outside article about it and 0.29% of those that cited none. They ran the outside sites themselves, so it shows what AI does with coverage, not how hard coverage is to earn.
- Every [NEED]. Ours wanted the sender’s name, a price and a page to link to. A pitch with a guessed fact is worse than none.
- The link text is your name or your address. Google lists keyword links in articles and press releases sent to other sites as link spam.
- Never pay for a mention or ask friends to post one. Google’s spam policy names both paid links and attempts to manipulate AI answers.
- Measure it. Ask step 5’s ten questions before you send, and again a month later.

Then: "Read ai-answers.md and the Google results saved for searches.md. List every Reddit thread and YouTube video in either, and where each appeared. Using treg, read up to three of the Reddit threads with their comments. Save community.md: each thread's title, whether it still takes comments, what it says about my brand or my kind of product, and that subreddit's rule on self-promotion. Pick the one thread where I could most honestly help and draft a reply that answers the question and says who I am. Post nothing. Cap $0.10."

Reddit and video. ChatGPT cited no Reddit thread and no video in our 30 answers. Google’s results for the five searches in searches.md held two threads and one video, so the second prompt reads both. On 7 Dec it took two and a half minutes and one cent. Both threads still took comments. One asked about our kind of product, in a community whose rule allows some self-promotion, and Claude drafted a reply that opens by saying who we are. The other community’s rule generally prohibits it, so we left that thread alone. Read the rule on the community’s own page before you post, and open the thread first: Reddit counted 13 comments on ours and only three could be read. SE Ranking (https://www.youtube.com/watch?v=reOltoeO_zU) tracked 482 Reddit posts that AI answers cited over three months. None had zero comments, and the 42 that showed in every check were cited about 52 times more than posts that showed once. One reply, from your own account, with your name on it. No bought threads and no second accounts.

Skip these. Bought mentions and staged forum threads. “Independent” review sites that you run yourself. Your own “best” list with yourself in first place. Links bought to raise a score with AI crawlers: a practitioner who promoted it (https://www.youtube.com/watch?v=eIZ2BCI1pTM), then tested it for several months, now says it matters far less than he thought. A visibility dashboard: its score is a sample of someone else’s questions. Yours are in step 5.

Other honest routes. Answer journalists and podcast hosts who ask for sources in your field. Publish one number from your own customers that others can quote. Add an About page that says who you are; step 2 showed we had none. A press release is a document for journalists. Nobody has shown that it teaches an AI anything.

More than ten pages. Two of our open-source skills widen this step. The AEO workflow ({BASE}/aeo) finds the sites four AI engines cite and the people behind them. REA for SEO ({BASE}/rea-seo) does the same for a company that is already named: in our Lovable run on 2 Dec 2026, 56 of the 113 sources ChatGPT listed were review and "best" lists. Those lists are where a pitch belongs.

Next: Send the three yourself. Write the date in log.md.

treg does: Nothing new here. It uses step 5’s answers; Claude Code reads the pages itself.

You decide: Who you ask and what you say. One honest pitch a week, not fifty templates.

## Ways to get SEO data into Claude

Read on 27 Nov 2026 from each provider's own pages. We ran the first and last rows.

| Way | What you get | Cost | The catch |
|---|---|---|---|
| Google Search Console | Your own queries, pages, clicks and index status | Free | Your site only. Nothing about anyone else |
| Search Console’s AI report | Impressions and, since 1 Dec 2026, clicks in AI Overviews and AI Mode, by page | Free | Queries only as groups, in a card that is still rolling out. Since 9 Dec 2026 your agent can read the by-page numbers: ask for Search Console data with the generative AI scope |
| Ahrefs’ hosted connector | Rankings, keywords and backlinks for any site | A paid plan, Lite or higher | Each call spends API units |
| Semrush’s hosted connector | Keywords, rankings and competitors | Plans that include 50,000 API units | Units refresh on renewal |
| DataForSEO directly | Keywords, results, rankings and backlinks | Pay as you go, $50 minimum top-up | Its Google result links came back as redirects in our run |
| treg.to | Search Console on your own account, plus keyword, results, ranking, backlink and AI answer data from several providers | Search Console free. Our steps 1 to 9 cost $0.42 | Pay per call. No dashboard |

Rule: Search Console first. Pay only for data about sites that are not yours.

## Claude Code skills and connectors for SEO, and what each needs from you

Two are ours. Both are open source and run on treg.to, and each does one job from this playbook in more depth than a single step can.

| Ours | What it does | What you bring | Where it fits |
|---|---|---|---|
| REA for SEO ({BASE}/rea-seo) | You name a company. It pulls that company’s Google traffic, keywords, pages, links and AI answers, shows which pages bring the visits, and ends with the moves to copy, each with a prompt | A company name. It quotes each price before it spends and stops at a cap you set, $8 unless you change it | After step 4, when one competitor is worth a full study |
| The AEO workflow ({BASE}/aeo) | Four steps in one prompt: what buyers ask, which brands ChatGPT, Gemini, Perplexity and Google’s AI Mode recommend, the sites those answers cite, and the people behind those sites | Your product. Its own cost card estimates about $0.31 a run | With steps 5 and 12. Step 5 asks ChatGPT only; this asks four engines |

To run the first, type: `Set up treg with {BASE}/llms.txt, then follow {BASE}/skills/rea-seo/SKILL.md to reverse engineer [company]'s SEO and AI answers.` The second is one prompt you copy from its page. Neither changes your site.

The rest are other people's. We read these repositories on 27 Nov 2026. We have not run them end to end. Star counts are from 21 Dec 2026.

| Repository | Stars | What it does | What you bring |
|---|---|---|---|
| coreyhaines31/marketingskills | 67.5k | Nine SEO skills: audit, AI SEO, schema, site structure, content plan | Nothing for the skills. Your own keys for live data |
| AgriciDaniel/claude-seo | 36.4k | An audit with 28 sub-skills. Reports only, apart from index submissions | Nothing required. Optional Google, DataForSEO and other keys |
| every-app/open-seo | 31.1k | An open-source SEO app with its own connector | A data account, or its hosted plan |
| zubair-trabzada/geo-seo-claude | 12.4k | An AI-search audit with scores. It has no ranking or volume data | Nothing |
| TheCraigHewitt/seomachine | 7.7k | Long articles written into WordPress as drafts | Search Console and Analytics keys, a DataForSEO login, a WordPress password |
| AminForou/mcp-gsc | 2.5k | A community Search Console connector, 21 tools | Your own Google Cloud OAuth client |
| Illyism/seo-skills | 2.6k | 30 skills. Several edit your code and open or merge changes | Most need nothing. Some need Ahrefs or DataForSEO |

## Every run behind this playbook

| Run | Date | What came back | Metered on treg.to |
|---|---|---|---|
| Steps 1 to 9, each printed prompt typed as written, in order, in one empty folder (9 prompts, 40 minutes) | 27 Nov | baseline.md, striking.csv, audit.md, a 292-keyword file, gaps.csv, 30 ChatGPT answers, brief.md, draft.md, refresh.md, links.md | $0.42 |
| Steps 10 and 11, in a new folder: a page published 19 Nov, three planned links, and seven real changes from our log | 30 Nov | Index, sitemap, link and match checks; a verdict per change and one page for the week | $0 |
| Three more prompts in the same folder: four extra audit checks, the brand check, and step 12 | 30 Nov | Extra checks in audit.md, three brand answers, mentions.md with three draft pitches | $0.01 |
| One open-source skill’s keyword grouping, on 12 keywords, on two providers | 26 Nov | On the first provider the result links were redirects and nothing grouped. On the second, 11 groups | $0.03 |
| Step 5 again in a new folder, then four more: the search check, two questions asked 20 times each, the Reddit and video check, and the live open test. The search and Reddit prompts were reworded after a first try, then typed again as printed | 7 Dec | 30 answers, searches.md with 26 searches, counts for 40 more answers, community.md with one draft reply, three opens of our home page | $0.33 |

## Glossary and questions

- **Search Console**: Google’s free report of the searches and pages that bring people to your site (step 1).
- **Impression**: One time your page was shown in a result. Not a visit.
- **Position**: Where your page sits in the results, averaged. 1 is the top.
- **Striking distance**: Queries where you already rank just off the top, positions 5 to 20 here (step 1).
- **Indexed**: Google has stored the page and can show it (steps 2 and 10).
- **Search bot**: The crawler that decides whether an AI assistant can cite you: OAI-SearchBot, Claude-SearchBot, PerplexityBot (step 2).
- **Difficulty**: A provider’s estimate, 0 to 100, of how hard a keyword is to rank for. Each provider has its own (step 3).
- **Brief**: One page that says who searches, what the top pages cover, what they miss, and what only you can add (step 6).
- **AEO, GEO**: Names for being named in AI answers. Google says it is still search (step 5).
- **Internal link**: A link from one of your pages to another (step 9).

### Can Claude Code do keyword research on its own?

No. The model has no search data of its own, so any volume or difficulty it gives without a data source is invented. Connect one: Search Console for your own site, and a keyword data provider for everything else. In our run the volumes came from DataForSEO through treg.to, and the prompt says never estimate a number.

### Will Google penalise AI-written content?

Google's guidance does not ban AI content. Its spam policy is about scale without value: many pages made to rank and not to help. The same guidance calls a manual fact check of AI content critical before publishing, and that covers titles, descriptions and structured data too. So write few pages, from your own facts, and check every one.

### Do I need llms.txt or special schema to appear in AI answers?

Not for Google. Google's own page says Search ignores llms.txt, that no special schema is needed for AI features, and that there is no need to break content into small pieces. To be cited by ChatGPT, Claude or Perplexity, their search crawlers must be allowed in robots.txt. Their documentation gives no formatting advice beyond access.

### How long until SEO changes show results?

There is no rule. Practitioners we read wait days to two weeks for technical fixes, one to three weeks for titles, four to eight weeks for content, and longer for links. This playbook logs every change with a date and reads the result after 28 days. That number is our choice, not Google's.

### How much does it cost to run this playbook?

In our 27 Nov 2026 run steps 1 to 9 cost $0.42 on treg.to: keyword data $0.23, competitor rankings $0.10, 30 ChatGPT answers $0.08 and page reads about a cent. The brand check and step 12, run on 30 Nov, added under a cent. Search Console calls are free because they run on your own Google account. Claude Code's own usage is separate.

### Can an agent get my site to rank?

It cannot promise that, and neither can this playbook. An agent can show what you rank for, fix what is on the page and draft what is missing. It cannot create demand or the reputation that comes from other sites mentioning you. The most common complaint we read was a technically clean site whose traffic did not move. Step 12 is a first, honest action on that.

### How do I connect Google Search Console to Claude Code?

Two ways. This playbook uses a connected account: after setting up treg.to you ask Claude Code to connect Search Console, approve the link Google shows you, and the agent can then read your queries and pages. Calls on your own connection are free. The other way is a community Search Console connector that you run yourself with your own Google Cloud OAuth client; one is listed in the skills section on this page.

### What are the best Claude Code skills for SEO?

It depends on the job. The skills section on this page lists the public repositories we read on 27 Nov 2026, with what each does and what it needs from you: audits, AI-search checks, article drafting and a Search Console connector. Most work with no account, and most have no ranking or search volume data of their own, so pair one with a data source before you trust a number.

### How do I use Claude as an SEO assistant?

Start with your own data, not a blank prompt. Connect Search Console, save one file that says what the site sells and to whom, and ask what the site already ranks for (step 1). After that each step here is one prompt: keyword numbers, competitor gaps, what ChatGPT answers, a brief, a draft, a refresh. Claude reads and drafts; you decide what is published.
