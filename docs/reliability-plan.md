# Reliability plan — making FORGE able to show it is useful

Goal: every one of the five capabilities produces an output that a person can check
against its sources, and the system measures — in ordinary use, not only in a one-off
experiment — whether its proposals were right. "Useful" must be something FORGE can
show from its own records.

The five capabilities (and the question each answers):

| Capability | Question |
|---|---|
| Technology understanding | What can this technology actually do? |
| Dormancy diagnosis | Why has it not been exploited so far? |
| Opportunity discovery | Are there industrial applications, including ones the inventors did not imagine? |
| Industrial matching | Which companies may have a problem this technology helps solve? |
| Prioritisation | Where should the TTO's and the venture builder's limited time go? |

## Design principles (apply to every slice)

1. **Checkable output.** Every statement points to a quoted source (rule 1). Where the
   Engine has no source it says "unknown — to verify" and names the check, never fills in.
2. **Asset-level, not sector-level.** Market signals describe a field; prioritisation must
   also use what distinguishes THIS asset (demonstrated performance, gap to requirements,
   rights, team, prototype, diagnosis).
3. **Attribution.** Every application and company records who proposed it — the Engine,
   a person, or a person editing an Engine proposal — so added value can be measured.
4. **Snapshot at decision time.** What the Engine said is frozen when a person acts on
   it (already done for routing and diagnosis; extend to every capability).
5. **Replayable at a date.** An assessment can be run "as of" a past date with every
   source filtered to that date, so the Engine can be judged on cases whose outcome is
   now known without seeing that outcome.

## Slices (in order; each one = code + tests + commit)

### T25 — Asset dossier (foundation)
Several documents per asset, each with: kind (patent, publication, deliverable,
disclosure, technical report, test results, valorisation history, other), date,
confidentiality level (public / internal / confidential), provenance and hash.
Upload from the asset page; the LLM reads each document into **dated, quoted facts**
of fixed types (performance + conditions, limit, prototype, cost, team, IP/rights,
history event: company contacted / feedback / licensing attempt / funding). Facts
whose quote is not in the document are dropped (same check as T23).
*Unlocks:* Level 2 and Level 3 information for every later slice.

### T26 — Technology assessment card
Core function, demonstrated performance (with test conditions), advantages over
alternatives, limits, **missing evidence** — each item from dossier facts or profile
quotes. Shown at the top of the asset page; feeds T28 and T30.

### T27 — Opportunity discovery with the requirement gap
Per application: industrial process, specific problem, current solution and its limits,
value, **minimum performance required**, **gap to demonstrated performance**, sources.
A requirement without a source is labelled "assumed — to verify" (a hypothesis, rule 4).
Applications different from the inventors' are flagged as such. Attribution recorded.

### T28 — Company discovery beyond the university's own graph
Free, sourced candidate companies per application, each with a role (end user /
producer-integrator / licensee / development partner) and a verifiable reason:
- for-profit participants of EU projects on the same problem (CORDIS open data,
  organisations file, linked project as evidence);
- applicants of neighbouring patents (EPO OPS) as producers / licensees;
- graph ties (Layers 0–2) still ranked first.
Companies suggested from model memory alone are not accepted.

### T29 — Dormancy diagnosis on ten causes
Technical, economic, market, application, IP, team, timing, visibility, resources,
information gap. For each: evidence for, evidence against, confidence, surmountable or
structural, and the check that would settle it. Reuses the existing rule-based
barriers and adds the dossier's history events (T25). "Information gap" is a legitimate
answer and is counted, not hidden.

### T30 — Prioritisation that tells assets apart
Recommendation **Advance / Investigate / Park / Release candidate** with the reason and
the single most decisive missing piece of information. Asset-level factors from T26–T29
(performance gap, prototype, rights clarity, residual life, team, diagnosis
surmountability, number and quality of sourced companies) plus the existing market
signals; transparent, config weights (rule 2). Portfolio view: "given capacity N, these
N, and why each one is in and the next one is out".

### T31 — Evaluation mode ("as of" a date) and the assessment report
Split: **T31a** (done) = the admission rule over stored inputs, the ledger, the leak check and
the run manifest; **T31b** (done) = the report export, date-filtered re-queries of the streams and
the contamination probe. Still open: loading the H2020/FP7 CORDIS exports (only Horizon Europe is
loaded, so a cut-off before 2021 finds few EU projects), and dating the curated S3 corpus (entries
without a publication date are never used in a past run).
- Every source filtered to the date: forward citations and neighbouring patents by
  date, CORDIS projects by start date (adding the H2020/FP7 exports), graph ties by
  their dates, dossier documents by their date, S3 corpus by publication date.
  Automated leak tests.
- Run manifest frozen per run: model, prompt versions, config hash, sources and dates.
- Optional contamination probe: what the model says it already knows about the case.
- **FORGE Asset Assessment Report** export with fixed sections A–E (technology,
  diagnosis, applications, companies, recommendation), the same template a person can
  fill in.

### T32 — Measuring usefulness in ordinary use
From records FORGE already keeps (fit records, validations, decisions, outcomes) plus
attribution (principle 3):
- how many Engine-proposed companies reached a confirmed need / a fit record, compared
  with person-proposed ones;
- how many Engine-proposed applications differed from the inventors' and were confirmed;
- diagnosis versus the cause later confirmed by the TTO;
- ranking quality against later outcomes (rank metrics with confidence intervals, not
  single percentages);
- time from intake to first validated need.
One "Usefulness" page; numbers feed the quarterly recalibration already in place.
**Done** (src/forge/usefulness.py, /usefulness, `forge usefulness`, stored with each recalibration run).

## Separate track — before any real data

Production instance (not the public demo) — **login, roles and the start-up guard done (T33, docs/production.md)**: EU hosting, login and roles, an LLM endpoint
that meets the EU-hosting policy with no data retention, DPA and confidentiality
agreements, `governance.yaml` in production mode. Rule 6 forbids real portfolios in the
development/demo instance.

## Known limits that code does not remove

- The language model may already know what happened to a well-known technology; the
  replay mode reduces and measures this, the prospective use removes it.
- Weights must be fixed before they are judged on the same cases (calibrate on one set,
  check on another).
- Free company sources cover EU-project participants and patent applicants well, small
  firms with no projects or patents poorly.
- Free market-demand signals: TED public tenders (S5, T35) show paid PUBLIC demand only, from
  December 2016; absence of tenders is not evidence against a market (positive-only). EEN
  technology requests have no public API or reuse terms: entered by the TTO as Workspace Needs.
- Public company registers (checked Dec 2026, not built): the Italian innovative-startup
  register and Companies House's free monthly CSV carry sector codes (ATECO / SIC) and
  names but no description of what a company does, so they cannot be matched to a
  technology beyond the sector; neither licence was confirmed. EDGAR full-text search
  requires a contact e-mail in every request.
