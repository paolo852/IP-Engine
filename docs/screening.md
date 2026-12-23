# EU results: bulk screening from CORDIS

Screens the EU health projects that have ended (or end within six months) and drafts a Result Card for
each. People decide what to keep. Page "EU results"; rules in `config/screening.yaml`.

## Working order
1. **Load** the projects: `forge screening load` (about 115 MB to download). On a hosted demo, set
   `FORGE_SCREENING=1`: it runs once per database, in the background.
2. **Read the public summaries** of the projects you care about: the button on the card, or
   `forge screening read --view audit`. It reads one CORDIS page at a time, with a pause.
3. **Draw the audit sample** (40 projects at random): `forge screening audit`, or the page.
4. **Triage**: keep, exclude with a reason, or ask for more information. Kept projects need a route and a next action.
5. **Open an asset** from a kept project, or export the list as CSV.

## What is loaded
Horizon 2020 Societal Challenges and Horizon Europe Pillar II. A project counts as health when it belongs to the
health part, or when CORDIS files it under clinical medicine, medical biotechnology, pharmacology or medical engineering.

Checked on the exports of 22 December 2026:

| Step | Projects |
|---|---|
| Read | 60,017 |
| In the two pillars | 15,405 |
| Health | 3,053 |
| To screen | 1,039 |
| With a delivered output recognised | 404 |

The load took 14 seconds and 120 MB of memory. 488 project rows arrive broken in the CORDIS file and are repaired;
136 rows, all in the deliverables files, cannot be read and are counted.

Set aside, with the reason shown: coordination and co-funding actions, projects still running, projects without a
university, research or public partner. This is not a verdict on eligibility.

## How to read a card
- **Every signal has its quote, its source and a confidence.** Low: only in the project's plan. Medium: in something
  delivered or reported. High: in two independent places.
- **The plan is not the result.** Before the summary is read, about half of the projects to screen have no
  proposed result type. In a test on 30 projects drawn at random, 28 had a public summary; reading it cut those
  without a type from 15 to 7, and those with the route "Identify the result first" from 25 to 8.
- **A proposed type can be wrong.** It comes from words, not from understanding: in the same test a drug project was
  proposed as a data set, because its deliverables named a database. The audit sample measures how often this happens.
- **Some projects are only loosely about health**, such as algae or connected vehicles. Exclude them as "Not a health result".
- **Clinical level C0–C5.** The programme defines only the two ends; C1–C4 are our working definitions, to confirm with
  the clinical partners. The Engine never proposes C5.
- **Hospitals** are recognised by name, so some are missed.
- **Nothing found is not evidence of nothing.**

## What the Engine does not do
It does not rank projects, name the owner of a result, decide eligibility, give a TRL or a regulatory class, or store
people and contacts. It never suggests the challenge route, because no challenge is entered yet.

## The audit
Reviewers give their own result type and clinical level for each sampled project. The page then shows the share worth
keeping and how often the Engine agreed, each with its margin of error. Reviewers see the Engine's proposal, so
agreement can be slightly too high.

## The EU result platforms
Some projects publish their results on the Commission's own showcases. The Engine looks for those pages by project
number: "Check now" on the page, or `forge screening platforms`. On a hosted demo it runs after the load, at most once a week.

| Platform | How it is connected |
|---|---|
| Horizon Results Platform | Read through the Funding & Tenders Portal's public search API |
| EU Innovation Platform | Same API. Since June 2026 it holds the results meant for the market, which used to be on the Horizon Results Platform |
| Innovation Radar | Not read: the site refuses automated access. The Commission's Radar mark arrives with some pages above; people add other links |

Checked on 23 December 2026: 1,918 published results, 45 health projects with at least one page, 37 of them among the
1,039 to screen. Four of the 37 carry the Innovation Radar mark. The check took 29 seconds.

- **Only links, dates and the Radar mark are stored.** The platforms' terms say that what partners write (title,
  description, type, needs) can be reused only with their agreement. The Engine does not ask the API for those texts.
  Open the page to read the offer.
- **A page is a lead, not proof.** It adds a question to the card; it never changes the result type or the clinical level.
- **No page means little.** Few projects publish one, and results moved in June 2026 stay hidden until their owner republishes them.
- **Adding Innovation Radar links.** One at a time on the card ("Add a page you found"), or many with
  `forge screening platforms --csv file.csv` (columns `project_id` and `url`). One bad line stops the whole file. Links
  added by people survive every reload.
- **What could break it.** The API is documented for external systems, but the index that holds these pages
  (`SEDIA_HORIZON`, the public key both sites use in the browser) is not in that documentation, so it may change without
  notice. If a read fails or is incomplete, nothing is changed.

## All the other fields
Since T43 the load also brings the finished projects of every other part of the two programmes. They do not appear in this
list: they feed the results map (`docs/results-map.md`).

## Not connected
- Not yet: matching with published challenges, readiness classes, Opportunity Notes, regional breakdown (the region code
  of each partner is stored).
