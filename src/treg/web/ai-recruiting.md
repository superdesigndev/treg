# The AI recruiting playbook (2026), with Claude Code

Seven steps for a recruiter or a founder hiring, with no LinkedIn Recruiter seat. Each step is a prompt to type, what comes back, what to check and what to do next. All seven were run in order in Claude Code on 21 Dec 2026, one role, one session: 300 people found, 133 kept, 129 profiles read, about 17 minutes of machine time, $0.72 on treg.to. By hand we estimate about 14 hours; the basis is under "What it costs". The agent never logs into LinkedIn, never sends a message and never scores anyone. The page: {BASE}/ai-recruiting

## Can Claude Code be used for recruiting?

Yes, for the desk work. You describe each job in a prompt and Claude Code does it in a folder on your computer: it turns your intake notes into a brief and a list of questions for the hiring manager, writes a scorecard, searches for people through a data tool such as treg.to, records why it removed each person, reads the public profiles and copies out the line behind each must-have, and drafts a first message for the people you pick. It does not log into LinkedIn, send anything, or score, rank or reject anyone. You approve each paid step and you choose who to call. This playbook is the seven prompts, in order, with what came back when we ran them on 21 Dec 2026.

## Where to start (symptoms and steps)

- The brief changes after the hiring manager sees the first candidates. Go to step 1
- A good fit means one thing to you and another to the hiring manager. Go to step 2
- You have no LinkedIn Recruiter seat, or cannot justify the renewal. Go to step 3
- A sourcing tool returns people who miss a hard requirement, and cannot say why. Go to steps 3, 4
- You cannot explain a match score to the hiring manager or to the candidate. Go to steps 4, 5
- Profiles are out of date by the time you call. Go to steps 4, 5
- The shortlist goes over with your opinion and no evidence. Go to step 6
- You have no InMail, or your messages sound like everyone else's. Go to step 7

## How do I start recruiting with Claude Code?

Step 0 · Start · Setup

You need a role to fill, your notes from the intake call (the first call with the hiring manager about the role), Claude Code and ten minutes. No code, and no LinkedIn Recruiter seat. Every step after this one is a prompt you type; it ends in a file, and the next step reads that file.

1. **Install Claude Code** and open it in an empty folder. Use one folder per role.
2. **Set up treg.to.** Paste the line below into Claude Code and follow it. A new verified account gets $1.00 of credit, once. The run on this page cost $0.72.
3. **Save your notes** as `role.md`: who you are, the client, the role, the location, the pay, who it reports to, then your notes from the call as you took them. Do not tidy them. Step 1 finds the gaps.

Paste into Claude Code:

```
set up treg - https://treg.to/llms.txt
```

Example · role.md:

```
Me: Jordan Lee, recruiter at Harbor Talent (made up for this example)
Client: Tidewell, a zero-sugar electrolyte drink mix brand, 40 people, Austin, Texas
Role: Supply Chain Manager
Location: Austin, Texas. Hybrid, three days in the office. Would relocate the right person from elsewhere in the US.
Pay: $110,000 to $135,000 base
Reports to: the COO

Notes from my intake call with the COO:
- They use two contract manufacturers (co-packers) and one warehouse partner. Nobody owns them full time today.
- Must have run co-packers for a food, drink or supplement brand. Not a factory manager.
- Must have done demand planning for products sold in retail and online.
- Nice to have: launched in Target or Walmart; NetSuite.
- Not from a company with more than 5,000 people. "They won't cope with our mess."
- Do not approach anyone at our two co-packers or at our warehouse partner.
- Wants a shortlist of five in two weeks.
```

Everything in the example is made up: the recruiter (Jordan Lee at Harbor Talent), the client (Tidewell, a zero-sugar electrolyte drink mix brand) and the co-packer and warehouse names that appear after step 1. A co-packer is a contract manufacturer: a factory that makes a brand's product for it. The people our run found are real, so none of them is shown. They appear as Candidate A, B and C, and every profile line, address and phone number in an example on this page is invented.

The agent in this playbook never logs into LinkedIn or any other site, never sends a message and never applies a score. It reads public profile data through treg.to, and you approve each paid step.

**Next.** Type the prompt in step 1.

## How do I turn intake notes into a brief and questions for the hiring manager?

Step 1 · Brief · Run 21 Dec · $0

Symptom: The notes from the call contradict themselves, and you find out after you have sent five people.

**You have.** `role.md` from the start page.

Type this:

```
Read role.md. Write brief.md, one page at most: what this person will do in their first six
months, who they are today (titles and kinds of company), and where they probably work now.
Use only what the notes say; where the notes are silent write "not in the notes". Then write
questions.md: everything in my notes that contradicts itself, is missing, or will make the
search hard, as questions for the hiring manager. Include whether the pay fits the level.
Do not answer the questions for me.
```

**You get.** `brief.md`, one page: what the person will do, who they are today and where they probably work now. And `questions.md`: what to ask the hiring manager before you search. Ours was a 333-word brief and 23 questions (5 contradictions, 14 things missing, 4 that make the search hard), in under a minute, with no treg.to charge. Where the notes were silent the brief said "not in the notes", 8 times.

What came back · questions.md, four of our 23, shortened:

```
Things in the notes that pull against each other
2. "Launched in Target or Walmart" is a plus, but "not from a company with more than 5,000 people". Does the limit count the current employer only? Is a small brand owned by a large group in or out?
4. The title is Manager and the pay is $110,000 to $135,000, but this person would be the only owner of two co-packers, a warehouse partner and the demand plan. Does the pay fit that level?

Things that are missing
6. What are the names of the two co-packers and the warehouse partner? I cannot leave them out of the search without names.

Things that will make the search hard
20. People rarely write both must-haves on a public profile. If someone shows co-packers but not demand planning, will you still take a call?
```

**Check.**

1. No question answered for you. The prompt forbids it. Read that the agent kept to it.
2. No guess turned into a fact. Our notes said nothing about the first six months, so that section of the brief is three lines. That is correct. A full plan there would have been invented.
3. No company names from memory. "Where they probably work now" should list kinds of company. Named companies come from the search in step 3.

### Before step 2: take the questions to the hiring manager

Send `questions.md`, or ask the questions on a call. Add the answers to `role.md` under their own heading, in the hiring manager's words. The example below is what we added. Ours answered 5 of the 23 questions. The other 18 stayed open, and nothing in the later steps reminds you of them, so keep the file.

Example · add to role.md:

```
Answers from the COO:
- The two co-packers are Lonestar Blending and Hill Country Co-Pack; the warehouse partner is Capital Freight (all made up for this example).
- The 5,000-person rule is about the current employer only. A small brand owned by a large group is fine.
- Pet food and personal care count. Alcohol does not.
- A senior manager or a manager ready for more scope. Not a director or a VP: the pay will not stretch.
- If someone shows co-packers but not demand planning, I will still take a call.
```

**Next.** With the answers saved in `role.md`, type the prompt in step 2.

treg does: Nothing in this step. Claude Code works from your notes.

You decide: Which questions to put to the hiring manager, and what to do when an answer changes the role.

## How do I write a scorecard a public profile can be checked against?

Step 2 · Scorecard · Run 21 Dec · $0

Symptom: A good fit means one thing to you, another to the hiring manager and a third to the tool.

**You have.** `role.md` with the hiring manager's answers, and `brief.md`.

Type this:

```
Read role.md and brief.md. Write scorecard.md: the must-haves, the nice-to-haves and the hard
nos, one per line, never two requirements in one line. For each say what I would see on a
public profile that shows it, and what would only come out in a conversation. For each hard
no say whether it can be checked from data or only by asking. Keep it to what role.md says.
Do not add requirements.
```

**You get.** `scorecard.md`. A scorecard lists what the person must have (must-haves), what would help (nice-to-haves) and what rules them out (hard nos). Ours had 4 must-haves, 3 nice-to-haves and 7 hard nos, each with what a public profile can show and what only a conversation can. 5 of the hard nos could be checked from data and 2 only in part. It was written in the same step as the brief, in under half a minute, with no charge.

What came back · scorecard.md, two of our entries, shortened:

```
M1. Has run co-packers for a food, drink or supplement brand. Pet food and personal care count. Alcohol does not.
- On a public profile: a line in a job description that says they managed or onboarded co-packers or contract manufacturers, in a job at a brand in those categories.
- Only in a conversation: how many co-packers, and what they owned (contract, cost, schedule, quality).

H2. Current employer has more than 5,000 people.
- On a public profile: not there. The number is on the company's page, not the person's.
- Check: from data, when a company lookup returns a headcount. Where there is no number: only by asking.
```

**Check.**

1. Split requirements. "Never two requirements in one line" turned one sentence in our notes, demand planning for products sold in retail and online, into three must-haves: demand planning, for retail, for online. That one choice decides the size of the groups in step 5. Decide now whether you need all three shown.
2. The hiring manager's answers. Ours became two hard nos: not a director or a VP, and alcohol does not count. Check that yours were carried in. An agent can read "do not add requirements" as a reason to leave them out.
3. Nothing added. Every line should trace back to a line in `role.md`.

**Next.** Step 3 searches against this file.

treg does: Nothing in this step.

You decide: Whether a requirement that was split still counts as one.

## How do I find candidates without a LinkedIn Recruiter seat?

Step 3 · Longlist · Run 21 Dec · $0.37

Symptom: No Recruiter seat, or too few. A sourcing tool hands you a list and cannot say why a name is on it or off it.

**You have.** `role.md` and `scorecard.md`.

Type this:

```
Using treg, build a longlist for this role. First write search-plan.md: the job titles to
search (including the ones a person like this actually holds), the kinds of company to look
in, and the companies to leave out. Tell me the price of the searches before you run any, and
wait for my yes. Then search. Save longlist.csv with: name, current title, current company,
location, profile link, the search that found them, and a note. Save removed.csv with
everyone you took out and the reason: duplicate, at a company I must not approach, not in
this line of work, too senior for the pay, or current employer too large. Only remove for
company size when you have a number for it; if you do not, keep the person and write "size
not checked" in the note. Tell me how many each search found and name any search that
returned mostly unrelated people.
```

**You get.** `search-plan.md`, `longlist.csv` and `removed.csv`. A longlist is everyone worth a closer look, before anyone is read in detail. Ours ran 12 searches of 25 people each: 300 results, 167 removed with a reason for each, 133 kept. It took 4.3 minutes and $0.37: $0.21 for the searches and $0.15 to look up the size of each employer.

- Found, 12 searches: 300
- Not in this line of work: 67
- Too senior for the pay: 55
- Duplicates: 24
- Current employer too large: 21
- At a company not to approach: 0
- Kept: 133

21 Dec 2026, one role. The 21 people removed for size worked at 17 employers, each with a headcount over 5,000. None at the three named companies was expected: those names are made up.

| Search | Kept of 25 | Mostly unrelated |
|---|---|---|
| Title: Supply Chain Manager | 17 | no |
| Title: Senior Supply Chain Manager | 14 | no |
| Title: Operations Manager | 0 | yes, 25 of 25 |
| Title: demand and supply planning manager | 7 | yes, 14 of 25 |
| Title: co-manufacturing and contract manufacturing manager | 14 | no |
| Title: supply chain and operations manager | 6 | yes, 19 of 25 |
| Described: drink mix brands | 10 | no |
| Described: supplement brands | 8 | no |
| Described: Austin | 10 | no |
| Described: co-manufacturing managers | 15 | no |
| Described: demand planners at drink and snack brands | 22 | no |
| Described: pet food and personal care | 10 | no |

Kept per search. Three title searches returned mostly unrelated people. One data provider answered four title searches, and 61 of its 100 rows were unrelated. The other answered eight searches, and 6 of its 200 were. Nothing in the answers flagged it.

The shape of the files · invented rows, no real person:

```
longlist.csv
name,current title,current company,location,profile link,the search that found them,note
Candidate A,Supply Chain Manager,[a pet food brand],Denver area,[link],title: Supply Chain Manager,company size 60
Candidate B,Senior Demand Planner,[a drink mix brand],Chicago area,[link],described: demand planners,size not checked

removed.csv
name,current title,current company,location,profile link,the search that found them,reason
Candidate C,Director of Supply Chain,[a supplement brand],Los Angeles area,[link],described: supplement brands,too senior for the pay (title: Director of Supply Chain)
Candidate D,Operations Manager,[a car dealership group],Houston area,[link],title: Operations Manager,not in this line of work
```

**Check.**

1. The count per search. Some searches return mostly unrelated people. 3 of our 12 did: 25, 19 and 14 of 25. The prompt makes the agent name them. If it does not, ask.
2. A company size looked up by name can be a different company. Of the 134 employers we looked up by name, 7 answers were for another company with a similar name, and 5 of those carried a headcount that would have been wrong. Accept a number only when the company name that comes back matches the one you sent.
3. "Size not checked" does not mean small. 33 of our 133 carried that note, among them people at some of the largest food groups in the US, which came back with no number. Step 5 checks size again from the company link on each profile.
4. `removed.csv` is the agent's judgement. Our 67 "not in this line of work" were decided from a title and a company name. Skim them. A few people fit none of the reasons (one outside the US, founders, consultants); ours were kept with a note.
5. The same person twice. Two providers wrote the profile link in two forms, and 2 duplicates got through. They were caught in step 5.
6. The size lookup itself. The prompt says to remove for size only with a number. It does not say to go and get one. Our agent looked each employer up. If yours writes "size not checked" on every row, tell it to look up each current employer's size through treg and to quote the price first.

**The price, before it runs.** The prompt makes the agent quote the price and wait. Ours would have quoted about $0.25 for the searches and $0.15 to $0.30 for the size lookups. The charges were $0.21 and $0.15.

**Next.** Step 4 reads ten of these profiles before you pay for the rest.

treg does: Searches people by job title or by a plain description, 25 to a search, and looks up a company's headcount. Priced per call.

You decide: Which titles and kinds of company to search, and whether each reason for removal is right.

Go deeper: [The recruit skill]({BASE}/recruit), [People search]({BASE}/people-search), [People search for agents]({BASE}/use-cases/people-search), [Company data]({BASE}/company-api), [Pricing]({BASE}/pricing)

## How do I check candidates against the must-haves without a match score?

Step 4 · Evidence · Run 21 Dec · $0.02

Symptom: The tool gives each person a match score. You cannot explain it to the hiring manager, or to the person.

**You have.** `longlist.csv` and `scorecard.md`.

Type this:

```
Using treg, take 10 people from longlist.csv spread across the searches and read their
profiles against scorecard.md. For each person and each must-have, quote the line from their
profile that shows it and say which job and years it comes from. If only a job title
suggests it, write "title only". If nothing shows it, write "not shown". Give the date they
started their current job, and flag a profile as out of date if it has no current job,
several jobs marked current, or no change in over five years with no detail. Check the hard
nos that can be checked. Do not score or rank anyone. Show me the ten, and tell me the price
of doing the rest.
```

**You get.** A table of ten people. For each must-have it says one of three things. **Quoted**: the line from the profile, with the job and years it comes from. **Title only**: a job title suggests it and nothing on the profile says it. **Not shown**: nothing. It also gives the date the current job started, an out-of-date flag and the hard nos. The prompt names no file, so ask for one; ours was saved as `evidence-first10.csv`. Ours read 10 of 10 profiles in 2.1 minutes for $0.0155. Of 40 must-have cells (10 people, 4 must-haves), 16 were a quoted line, 4 title only and 20 not shown.

The shape of one entry · invented, no real profile is quoted on this page:

```
Candidate A. Supply Chain Manager at [a pet food brand]. Current job started Feb 2024.
Ran co-packers: quoted. "Ran two co-packers for a 30-person snack brand, 2021 to 2024." (Operations Lead at [a snack brand], 2021 to 2024)
Demand planning: quoted. "Owned the monthly forecast for every product we sold." (same job)
Planning for retail: title only
Planning for online: not shown
Hard nos: director or VP title, no. Employer size, 60 people. At a company not to approach, no.
Out of date: no
```

**Check.**

1. Open two or three of the ten profiles yourself and compare each quote, and its job and years. That is the point of this step. Our agent read profile data from a provider; it did not open the live pages.
2. "Title only" is not evidence. 4 of our 10 were profiles with titles and nothing else, so there was nothing to quote.
3. A quote is what the profile says. It is not proof that it is true.
4. Live profiles can disagree with the search results, on title and on employer. 1 of our 10 had a director title today though the search result said manager. 1 worked for an employer of 5,001 to 10,000 people, found only now through the company link on the profile.
5. Out-of-date flags. 3 of our 10: one with no current job, one with three jobs marked current, one with no change in over five years and no detail.
6. Every must-have quoted does not mean a fit. 2 of our 10 had all four. One was the director. The other took every quote from a VP job that ended in 2025.
7. A line from the About section has no job or years attached. 1 of our 10.

**Next.** If the ten read true, go to step 5. The agent tells you the price of the rest first. Ours quoted about $0.22; the charge was $0.21.

treg does: Returns the jobs, dates and descriptions on a public profile, from a data provider. Your agent does not log into LinkedIn.

You decide: Whether a quoted line really shows the must-have.

Go deeper: [Get a LinkedIn profile]({BASE}/use-cases/get-a-linkedin-profile), [LinkedIn endpoints and prices]({BASE}/catalog/linkedin)

## How do I screen a whole longlist with AI and not rank anyone?

Step 5 · Everyone else · Run 21 Dec · $0.21

Symptom: You read the first 30 profiles with care and skim the other hundred.

**You have.** The ten from step 4, checked by you.

Type this:

```
Go ahead with the rest of longlist.csv, the same way. Save evidence.csv. Then list three
groups: every must-have shown with a quoted line; one must-have not shown or title only; and
the rest. Tell me how many profiles you could not read and how many things you could not
check.
```

**You get.** `evidence.csv`: one row per person, with an empty first column for your marks. And three groups, which ours saved as `groups.md`. Ours covered 133 people in 4.9 minutes for $0.21. 129 profiles were read. 4 could not be read, and were still billed.

- A quoted line: 178
- Title only: 35
- Not shown: 303

516 must-have cells: 129 people read, 4 must-haves each. 34% a quoted line, 7% title only, 59% not shown. 21 Dec 2026.

| Must-have | Quoted line | Title only | Not shown |
|---|---|---|---|
| Ran co-packers | 60 | 18 | 51 |
| Demand planning | 70 | 16 | 43 |
| Planning for retail | 28 | 0 | 101 |
| Planning for online | 20 | 1 | 108 |

Of 129 people read. The three groups, of 133: every must-have quoted, 10. One not shown or title only, 16. The rest, 107, the 4 unreadable among them.

**Check.**

1. Lopsided groups. Ours came out 10, 16 and 107. The middle group was small because one requirement had been split into three lines in step 2, and few people write "for retail" or "for online" beside their planning line. 20 people with a quoted line for both co-packers and demand planning landed in the rest. If your middle group looks small, ask for the count by requirement: how many people show each must-have with a quoted line. With that requirement read as one line, ours would be 41, 48 and 44.
2. The groups ignore hard nos and flags. Our first group of 10 held 2 people with a director-level title today, 1 with no current job and 1 with two jobs marked current. Read the hard-no columns before you mark anyone.
3. Out-of-date profiles. 23 of our 129 were flagged: 14 with several jobs marked current, 6 with no current job, 3 with no change in over five years and no detail. Another 6 had a different employer from the search result, and 7 had a director-level title though the search result said manager.
4. Employer size, again. Looked up from the company link on the profile, 31 of 31 lookups returned a headcount. They found 10 more people at employers over 5,000.
5. A keyword match is not a reading. Our agent changed the status of 9 people when it read the lines: in one, "online" meant a warehouse coming online. It read the full lines only for the 30 people then in the first two groups. For everyone else the quotes were picked by keyword. Read every quote for anyone you mark.
6. What could not be checked. Employer size for 14 people: 4 with no number, 6 with no current employer, 4 unreadable. And two things no profile shows: which side of the table a job at a contract manufacturer was on, and whether the person would relocate.

**Next.** Open `evidence.csv` and put an x beside the people you want. Step 6 reads your marks.

treg does: Reads each public profile, at $0.00145 a profile in our run, and looks up employer size from the company link on it.

You decide: Who gets an x. The groups are not a ranking, and the agent rejects nobody.

Go deeper: [The recruit skill]({BASE}/recruit), [Get a LinkedIn profile]({BASE}/use-cases/get-a-linkedin-profile), [Company data]({BASE}/company-api)

## How do I write a shortlist the hiring manager can check?

Step 6 · Shortlist · Run 21 Dec · $0

Symptom: You send five names and a paragraph of opinion. The hiring manager asks why these five.

**You have.** `evidence.csv` with an x beside each person you want.

Type this:

```
I have marked the people I want in evidence.csv. Save shortlist.md: for each one, the quoted
evidence for each must-have, the must-have that is not shown (if any) as a question to ask
them, and one fact from their profile that is specific to them and relevant to this role,
quoted. Then write handover.md for the hiring manager: one short paragraph per person with
the evidence and the open questions, and no opinion about who is best.
```

**You get.** `shortlist.md`: for each person the quoted evidence, the question to ask where a must-have is not shown, and one quoted fact that is specific to them. And `handover.md`: a page for the hiring manager, one paragraph a person, with no opinion and no order of preference. Ours covered 12 people in under a minute with no charge. 10 had all four must-haves quoted and 2 had one question to ask. The handover paragraphs ran 65 to 144 words.

The shape of one handover paragraph · invented:

```
Candidate A, Supply Chain Manager at [a pet food brand] since Feb 2024. "Ran two co-packers for a 30-person snack brand, 2021 to 2024." (Operations Lead at [a snack brand], 2021 to 2024). "Owned the monthly forecast for every product we sold." (same job). Open: was that planning for products sold online as well as in stores? Nobody has been contacted.
```

**Check.**

1. You mark, not the agent. Our test marked by rule: the whole first group, then the first two of the second. So 2 of the 12 had a director-level title today and 3 carried an out-of-date flag. Marking by eye, you would skip them. The prompt has no rule for it.
2. The fact that is specific to the person. The message in step 7 is built on it, so check it against the profile. 3 of our 12 came from the About section, with no job or years.
3. No opinion and no contact details in `handover.md`. Ours had neither.
4. The questions left open in step 1. Nothing carries them forward. Add the ones that still matter to the handover yourself.

**Next.** Send `handover.md` to the hiring manager. Step 7 is for the people you both want to reach.

treg does: Nothing in this step.

You decide: Who is on the shortlist, and who you call first.

## How do I find a candidate's email and write a first message?

Step 7 · Contact · Run 21 Dec · $0.12

Symptom: You have no InMail, or you have used it up. Your messages sound like everyone else's.

**You have.** `shortlist.md`.

Type this:

```
Using treg, find a personal email and a mobile number for each person in shortlist.md. Tell
me the price first and wait for my yes. Verify each email. Save contacts.csv with the
address, what kind it is (work or personal), which data provider gave it, and the check
result, plus columns for date contacted, reply, next step and do not contact. Mark anyone
you could not find. Do not guess addresses. Then draft a first message to each person, under
80 words: who I am and who I am recruiting for in one line, the one fact about their
background that made me write, the pay range from role.md, and one question. No "exciting
opportunity". Save outreach.md. Send nothing.
```

**You get.** `contacts.csv` and `outreach.md`. Our run looked up 3 of the 12 people, a limit we set for the test, in 2.3 minutes for $0.12. A personal email was found for 3 of 3. The check passed 1, could not confirm 1 and failed 1. A mobile number was found for 2 of 3, and both were checked as live. The cost per person was $0.0232 to $0.0578, $0.0415 on average; at that rate 12 people would cost about $0.50. It wrote 12 drafts of 67 to 77 words. Three people is a small sample.

The shape of the files · invented, the address and number are examples:

```
contacts.csv
name,email,kind,data provider,check result,mobile,date contacted,reply,next step,do not contact
Candidate A,candidate.a@example.com,personal,[provider],valid,+1 512 555 0142,,,,
Candidate B,not found,,,,not found,,,,

outreach.md
Hi [first name], I'm Jordan Lee, a recruiter at Harbor Talent, hiring a Supply Chain Manager for Tidewell, an electrolyte drink mix brand in Austin. Your profile says you ran two co-packers for a 30-person snack brand. That made me write. The job owns two co-packers, a warehouse partner and the demand plan. Base pay is $110,000 to $135,000. Has your planning covered products sold online?
```

**Check.**

1. The check result, before you use any address. An email that fails its check should not be used. "Catch-all" means the mail server accepts every address, so the check cannot say this one exists. 1 of our 3 was valid, 1 catch-all and 1 invalid. The prompt does not say what to do with the last two; tell the agent not to draft to an address that failed.
2. Whose address it is. We did not verify that an address belongs to the person. The person's name was inside all three. "Personal" was the agent's reading of the domain.
3. Read the profile yourself before you call anyone. Each message stands on one sentence about the person. Check that sentence.
4. The flags, once more. Our drafts were written for the 2 people with a director-level title and the 3 with out-of-date flags, with no warning above them.
5. The client's name. The prompt puts it in the message. An agency often may not name the client at first contact. Change the prompt if so.
6. Where the candidate is. In the EU the first message is also where you tell the person about the data you hold on them. See the rules.
7. Nothing is sent. The agent saves drafts. You send from your own account, and you fill in "do not contact" the day someone asks.

**Next.** You send. Then keep replies and next steps in `contacts.csv`.

treg does: Looks up a personal email and a mobile number for a profile, and checks each. In our run a lookup that found nothing was not charged.

You decide: Whether to write to a personal address at all, and what you send.

Go deeper: [The recruit skill]({BASE}/recruit), [Find phone numbers]({BASE}/use-cases/find-phone-numbers), [Verify an email]({BASE}/use-cases/verify-an-email), [Pricing]({BASE}/pricing)

## What it costs

One run, one role, 21 Dec 2026. Spend is what treg.to charged for each call.

| Prompt | Time (min) | Spend | Paid calls | What was paid for |
|---|---|---|---|---|
| 1 Brief and questions | 0.7 | $0 | 0 | Nothing |
| 2 Scorecard | under 0.5 | $0 | 0 | Nothing |
| 3 Search plan and longlist | 4.3 | $0.3665 | 174 | 12 people searches; 167 company size lookups, 162 paid |
| 4 Evidence on ten | 2.1 | $0.0155 | 11 | 10 profiles; 1 company size lookup |
| 5 Everyone else, groups | 4.9 | $0.2125 | 155 | 125 profiles; 30 company size lookups |
| 6 Shortlist and handover | 0.7 | $0 | 0 | Nothing |
| 7 Contact for 3 people, and messages | 2.3 | $0.1246 | 5 | 3 personal email lookups; 3 mobile lookups, 2 paid |
| Total | 16.8 | $0.7191 | 345 |  |

**Machine time only.** The brief and the scorecard were written in one step, so their times cannot be split. The total of 16.8 minutes includes the gaps between prompts. Your reading and your approvals come on top. In the run, each "tell me the price and wait" was written down and treated as a yes.

**All 12 contacts.** With every shortlisted person looked up in step 7, the total would be about $1.10. That is an estimate from the average cost of the 3 we did look up.

**By hand: about 14 hours. An estimate, not a measurement.** Its basis: 300 search results skimmed at 20 seconds each (1.7 hours); the size of 134 employers looked up at 1 minute each (2.2 hours); 133 profiles read against four must-haves, with the lines copied out, at 3 minutes each (6.7 hours); 12 shortlist entries and handover paragraphs at 10 minutes each (2 hours); 12 first messages at 5 minutes each (1 hour). Finding contact details by hand is not counted. The time per item is our assumption.

**Listed price and charged price.** They differed on some calls. A profile read was listed at $0.0042 and charged $0.00145. A people search showed a headline price of $0.00 and was charged $0.022 or $0.0095 for 25 rows. The 4 profiles that could not be read were still billed, and so was one company lookup that found nothing. The number to trust is the price the agent quotes before each paid step. Compare it with the charge it reports after.

**What the total is.** $0.7191 is the sum of each call's own charge, 351 calls of which 345 were paid. We did not check it against the account balance. Claude Code's own usage is not in it.

**What the run did not do.** It looked up contact details for 3 people, not 12. It opened no live profile page to compare with the data. It sent nothing and logged into no site. It did not find out why 4 profiles could not be read. And it limited which data providers could answer, so your searches may be answered by others, at other prices.

**The rule.** Ask for the price before every paid step. Read the charge after it.

## The rules that apply to you

Facts from the regulators' own pages, read on 21 Dec 2026. Nothing here is legal advice. Which rules cover you depends on where you, your client and the candidate are.

### New York City: Local Law 144

The city's Department of Consumer and Worker Protection says the law "prohibits employers and employment agencies from using an automated employment decision tool unless" the tool has "been subject to a bias audit within one year of the use of the tool", "information about the bias audit is publicly available", and "certain notices have been provided to employees or job candidates". The same page says the notice must be provided 10 business days before the tool is used, and that enforcement began on July 5, 2023.

Source: [NYC DCWP: Automated Employment Decision Tools](https://www.nyc.gov/site/dca/about/automated-employment-decision-tools.page)

### European Union: the AI Act

Annex III, point 4(a), lists as high-risk "AI systems intended to be used for the recruitment or selection of natural persons, in particular to place targeted job advertisements, to analyse and filter job applications, and to evaluate candidates". The European Commission's page, last updated 27 November 2026, says "the rules for high-risk use cases in certain sensitive areas (Annex III) have been extended to 2 December 2027". Its own example of a high-risk tool is "CV-sorting software for recruitment".

Source: [AI Act Service Desk: Annex III](https://ai-act-service-desk.ec.europa.eu/en/ai-act/annex-3), [European Commission: regulatory framework for AI](https://digital-strategy.ec.europa.eu/en/policies/regulatory-framework-ai)

### European Union: data protection

The European Data Protection Board's guide for small business covers data you did not collect from the person, which is what a sourced profile is. It says "your organisation must provide the information at the latest within one month after the personal data has been initially obtained", and where the data is used to contact the person, "at the latest at the time of the first communication to the data subject". The guide lists the source of the data among the things to tell them. On objecting, it says that where data is processed for marketing "the data subject has a right to object to this processing without providing any reasons" and "the objection must lead to the immediate end of the processing for this purpose". The guide does not say whether a recruiter's message counts as marketing.

Source: [EDPB: respect individuals' rights](https://www.edpb.europa.eu/sme-data-protection-guide/respect-individuals-rights_en)

This playbook never has the agent score, rank or reject anyone. A person decides who gets an x, who gets a call and who is turned down. Whether a workflow that only finds and quotes falls under any of these rules is a question for a lawyer, not for this page.

**The rule.** The agent finds and quotes. A person decides.

## Where recruiters disagree

From public recruiter threads and talks, June to December 2026. Both sides of each are working recruiters. We do not settle any of them.

1. **AI builds the pool, or only prunes it.** Some let the agent turn the brief into searches and build the list. Others build the pool themselves and use AI only to review it. This playbook does the first, and shows you who was removed.
2. **Boolean or plain-language search.** A boolean search joins keywords with AND, OR and NOT. Some say their own boolean strings beat every tool. Tool vendors say boolean is on its way out. A third group uses AI to write better boolean.
3. **Automated sending.** Most keep AI to drafts, and a person sends. Some workflows and vendor agents send by themselves. This playbook drafts only.
4. **Work email or personal email.** Some will not write to a work address to recruit a person away from that employer. Others write to any address they find. A common order is phone, text and personal email first, then a LinkedIn message.
5. **Build or buy.** Some build their own workflow in Claude and drop paid tools. Others say a home-built workflow drifts and has to be maintained. One trainer advises recruiters not to build their own agents.

## Claude Code skills for recruiting, and what each needs from you

Ours first. The [recruit skill]({BASE}/recruit) is the packaged version of steps 3 to 5: paste a job post, and it searches, removes with a reason and gathers evidence in one run. It also looks up contact details. One difference matters: the skill ranks its shortlist, and this playbook does not. If you want no ranking, use the prompts above.

```
npx skills add superdesigndev/treg --skill recruit
```

Other people's public skills for recruiting. We read their READMEs on 21 Dec 2026. We have not installed or run them. Star counts are from the same day. Repositories whose main job is to drive your own LinkedIn session are left out.

| Repository | Stars | What it does | What you bring |
|---|---|---|---|
| [heuv-technologies/graviola-skills](https://github.com/heuv-technologies/graviola-skills) | 112 | A vendor's skills for recruiting and hiring, on its own people-search connector | The vendor's account |
| [zubair-trabzada/ai-recruiter-claude](https://github.com/zubair-trabzada/ai-recruiter-claude) | 47 | Job description analysis, batch resume screening, interview kits, salary benchmark, offer drafts | Claude Code, and resumes and a job description as files. It has no source of candidates |
| [kylezantos/soleio-design-hiring](https://github.com/kylezantos/soleio-design-hiring) | 35 | A sourcing adviser for design hires: it asks about your situation and recommends channels | Answers to its questions |
| [andrew-shwetzer/recruiter-plugin](https://github.com/andrew-shwetzer/recruiter-plugin) | 21 | 22 skills: hiring signals, company research, sourcing, resume screening, outreach, a pipeline kept in local files | Claude Code. API keys are optional. It installs with a script piped into the shell, so read the script first |
| [michaljuhas/recruiting-skills](https://github.com/michaljuhas/recruiting-skills) | 17 | Six skills: requirement analysis, a scoring rubric, a sourcing strategy, a candidate screener with evidence, an outreach writer | Copy one folder. You bring the profiles |
| [benmonopoli/open-greenhouse-mcp](https://github.com/benmonopoli/open-greenhouse-mcp) | 5 | A connector to the Greenhouse applicant tracking system, with read-only, recruiter and full modes | Greenhouse API credentials. Start read-only |

Several of these score or rank candidates. Read the rules before you use that part.

## Glossary and questions

- **Intake call**: The first call with the hiring manager about a role. Your notes from it are `role.md` (step 0).
- **Brief**: One page that says what the person will do, who they are today and where they probably work (step 1).
- **Scorecard**: The must-haves, the nice-to-haves and the hard nos, one to a line (step 2).
- **Hard no**: A fact that rules a person out, such as a current employer the client said not to approach.
- **Longlist**: Everyone worth a closer look, before anyone is read in detail (step 3).
- **Co-packer**: A contract manufacturer: a factory that makes a brand's product for it. It is in the example role, not in the method.
- **Quoted, title only, not shown**: The three things a must-have cell can say: the profile has a line for it, only a job title suggests it, or nothing does (step 4).
- **Catch-all**: A mail server that accepts every address, so a check cannot say whether one address exists (step 7).
- **LinkedIn Recruiter seat**: LinkedIn's paid product for recruiters, sold per user. This playbook does not use one.
- **InMail**: A paid LinkedIn message to someone you are not connected to.

### Do I need LinkedIn Recruiter to do this?

No. This workflow uses no LinkedIn Recruiter seat, no LinkedIn login and no InMail. The agent searches for people and reads public profile data through treg.to, which you pay for by the call. You need Claude Code or another coding agent, and the output is plain files in a folder. On LinkedIn Recruiter cost: LinkedIn sells Recruiter per seat, by quote, and we print no price because we could not cite one from LinkedIn's own pages.

### What does AI recruiting cost with this workflow?

In our 21 Dec 2026 run, one role cost $0.72 on treg.to: $0.37 to search 300 people and look up employer sizes, $0.23 to read the profiles of the people kept and check employer sizes again, and $0.12 to find and check contact details for 3 people. Looking up all 12 shortlisted people would have brought it to about $1.10, which is an estimate. Claude Code's own usage is separate. So is your time: the run was about 17 minutes of machine time, before your own reading and approvals.

### Does the AI rank or reject candidates?

No. In this playbook the agent never scores, ranks or rejects anyone. It takes people off the longlist only for reasons you set (a duplicate, a company you must not approach, another line of work, too senior for the pay, an employer over your size limit) and writes each removal and its reason to a file you can read. It sorts the rest into three groups by how many must-haves a profile shows with a quoted line. You put the x beside the people you want.

### Is it legal to use AI in hiring?

It depends on where you and the candidate are, and this is not legal advice. New York City's Local Law 144 prohibits employers and employment agencies from using an automated employment decision tool unless it has had a bias audit within one year, information about the audit is public and candidates have been given notice, according to the city's Department of Consumer and Worker Protection. The EU AI Act lists AI systems used for the recruitment or selection of people as high-risk, and the European Commission says those rules apply from 2 December 2027. Under EU data protection law, a person whose data you got from somewhere else must be told at the latest when you first contact them, according to the European Data Protection Board's guide for small business. The rules section of this page links each source.

### Does it work for non-technical roles?

Our run was a non-technical role, a Supply Chain Manager for a drink brand, so this is what the data could and could not show. Of 516 must-have cells across 129 profiles, 34% were a quoted line, 7% were a job title only and 59% were not shown. 15 of the 129 profiles were titles and nothing else. Most profiles had text to quote from (105 of 129 had 500 characters or more), but few people write every requirement down, so expect many cells that say not shown, and plan to ask. We did not test jobs whose holders are rarely on LinkedIn at all.

### Will it send messages for me?

No. The agent drafts a first message for each person and saves the drafts to a file. It sends nothing, and it never logs into LinkedIn or your email. You read each draft against the person's profile and send it yourself.

### How do I find employees without posting a job ad?

Search for people who already do the job. Write down what the person must have done, search by the job titles they hold and by a plain description of the work, take out the ones who do not fit and keep the reason, then read the profiles of the rest. Steps 3 to 5 of this playbook do that from three prompts. In our run, 12 searches found 300 people, and 133 were worth reading.
