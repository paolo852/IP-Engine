# Results map and health needs template

The results map lists what finished EU projects say they delivered or developed: one row per result, from every part of
Horizon 2020 Societal Challenges and Horizon Europe Pillar II. It is the supply side of a later match with health needs. The
template collects the needs from partners. Page "EU results map"; rules in `config/results_map.yaml` and `config/health_needs.yaml`.

## Working order
1. **Load**: `forge screening load`. The same load feeds the health screening and the map.
2. **Read the public summaries**: `forge screening read --view candidates --area all --limit 6500`. It reads one CORDIS page at a
   time, health projects first, and takes several hours. You can stop it: the next run goes on from there. On a hosted demo,
   `FORGE_SCREENING_READ=1` does it in the background.
3. **Draw the check sample** (100 rows at random) and answer on each row. The page then shows how many rows are real results.
4. **Filter and export**: `forge screening map --out map.xlsx`, or "Download as Excel" with the filters you set.

## Which projects
Finished, or ending within six months, with at least one university, research or public partner. Coordination and feasibility
actions are left out. Checked on the exports of 27 November 2026: 6,019 projects. Another 1,145 finished projects outside health have only
companies as partners: they are counted, not mapped.

## Where a result comes from
| Evidence | Source | Watch out |
|---|---|---|
| Delivered | A public deliverable that names a usable thing | Its description was often written before the work, so it may say "will" |
| Reported | A sentence of the "work performed" in the public summary | It is the project's own claim |
| Added by a person | Typed in, with the page that describes it | |

The project's plan is never a source. Versions of the same thing become one row. A row keeps its exact text and link.

## How to read a row
- **A row is a lead.** The rules read words, they do not understand them. Some rows are vague, partial or not a result.
- **Health use.** "Health project": the health part of a programme. "Possible": a medical field of science in CORDIS, or
  health words in the project's texts, which are quoted. "None named" does not mean there is no use: a sensor for industry
  may still answer a hospital's need.
- **TRL** appears only when the project writes one, with the sentence. "Planned" means it comes from the plan.
- **Partners are not owners.** CORDIS does not say who owns a result.
- **The order is by date.** It is not a ranking, and the map says nothing about eligibility.
- **A project without rows** may still have results: its texts did not name them clearly. Add them by hand on the project's card.

## The needs template
Partners fill in one row per need (`/health-needs-template.xlsx` or `forge needs-template --out F`). Column A says what is missing;
the first sheet counts the needs in each of the five groups. Every need has a source. The template asks for organisations and
roles, never for names or contacts of people. Row 2, hidden, holds the field keys the import will read: do not delete it.

## Not yet
- Reading the filled templates into a needs catalogue.
- Matching needs with results. Shared words are not enough across fields: it needs a language model that quotes its sources, and an
  analyst's check.
- Measuring what the map misses. The check sample measures only wrong rows.
