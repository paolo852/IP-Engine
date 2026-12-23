# FORGE Mining Engine — Consolidated Redesign Brief for Claude Code
> ONE authoritative brief. It supersedes the earlier separate notes and describes
> the Engine as it should now be, with all new features integrated. Put this file
> at the repo root as `CLAUDE.md` (or read it first every session). Work in thin,
> tested vertical slices, in the task order at the end. Do not rebuild what the
> existing prototype already does well — read the codebase first and evolve it.
---
## 1. What the Engine is (and is not)
The FORGE Mining Engine turns a research organisation's **dormant** intellectual
assets into a ranked, evidence-backed, committee-ready pipeline, and — this is the
new heart — links each asset to **named, reachable company needs** so the route to
valorisation is decided by real market evidence, not by a score.
- It is **orchestration over bought components**: connectors + a database +
  hosted-LLM calls + a transparent scoring model + a light interface + a
  relationship graph. The value is the METHOD, not novel algorithms.
- It is **NOT** a green-field ML platform, and **NOT** a research project.
- **Humans decide.** The Engine ranks, evidences, and proposes; the deal-flow
  committee decides. No component ever decides an asset's fate automatically.
### Scope — the stock, the new IP, and the Matching Workspace
Originally this Engine served only dormant stock; the scope was widened (Excellence
§1.2.2 and §1.2.5) and now covers three connected parts:
- **Dormant IP NOT in development** (already filed/disclosed, idle) → the five-step
  flow (screen → map → validate → decide → execute).
- **New IP** (at disclosure, doctoral result, project's final year) → the light
  track: a **day-zero brief** replaces screen + map, then the shared validate →
  decide → execute. Plus an explicit **renewal decision** at each patent deadline.
- **Matching Workspace** → Need / Capability / Match records, both directions
  (technology push, market pull), explicit match states, registers (open briefs,
  watch list). AI drafts become Needs only after a person validates them.
- Pre-disclosure material is **confidential** (owner + `view_confidential` only)
  and, in development, **synthetic only** (rule 6) — real disclosures never enter dev.
---
## 2. Non-negotiable rules (apply to every task)
1. **Grounding rule.** Every factual sentence the Engine emits carries a pointer to
   a stored evidence record. No source → no claim. Build it into the data model.
2. **Transparent scoring.** Documented weighted model, config-set weights, no
   black-box ML.
3. **Config, not code.** Dormancy thresholds and scoring weights are editable
   configuration, never hard-coded.
4. **Hypotheses stay hypotheses.** A need is never "known"; it is hypothesised and
   only becomes real after human validation. Never present a hypothesis as a need.
5. **The Engine does not guess TRL.** TRL comes from the inventor, not from the
   patent text.
6. **No real/confidential data in development.** Synthetic/public only. Real
   portfolios and any personal data enter only under GDPR/EU-hosted protocols.
7. **Licence separation.** Derived signals stored separately from licensed raw
   data; nothing requires republishing licensed records.
8. **Tests with every slice.** This system is mostly integration — fragility is the
   main risk. Every task delivers code + passing tests incl. edge cases.
---
## 3. Architecture (five layers + governance + the graph)
```
Sources
  University assets (patents · disclosures · software · theses · KERs)
  Free public feeds (EPO OPS · PATSTAT · CORDIS · Innovation Radar)
  Licensed feeds (Dealroom/Crunchbase · optional patent analytics)
  University Relationship Graph  ← NEW data pillar
        │
  L1 Ingestion & connectors      (connector framework · scheduler · dedup/entity-res)
  L2 Asset store                 (unified schema · PostgreSQL · provenance per field)
  L3 Enrichment                  (application decomposition · grounded briefs ·
                                  4-stream cross-referencing · need-hypothesis gen)
  L4 Scoring, clustering, routing (dormancy rules · ventureability score ·
                                  sector clustering · routing matrix)  
  L5 Output & human interface    (decision-first briefs · need-matching view ·
                                  committee dashboard · decision/outcome capture)
  Governance (cross-cutting)      (grounding/audit · RBAC · GDPR/EU-hosting ·
                                  prompt-injection hygiene · licence separation)
```
---
## 4. Data model (minimum)
- **asset**: id, type {patent|disclosure|software|dataset|thesis|project_result},
  source_layer, title, abstract, claims_or_description, inventors[], owners[],
  co_owners[], legal_status, key_dates{}, fee_status, encumbrances,
  linked_publications[], provenance per field.
- **evidence_record**: asset_id, stream|source, date, match_strength, snippet,
  link. (Backs the grounding rule.)
- **company**: id, name, registry_id, sector, size, country.
- **relationship**: company_id, university_unit, type {research_contract,
  collaborative_project, spin_off, industrial_phd, lab_sponsor, alumni_employer,
  committee_member, other}, topic, dates, strength, source_layer {0|1|2}.
- **contact** (restricted): company_id, person, role, email, lawful_basis_flag.
  Isolated behind stricter RBAC; company-level matching must work without it.
- **need_hypothesis**: asset_id, company_id, hypothesised_need (sentence),
  track {customer|producer}, strength {weak|medium|strong}, evidence[], rationale.
- **need_validation**: asset_id, company_id, track,
  outcome {need_confirmed|need_denied|no_response}, note, date.
- **inventor_trl_check**: asset_id, trl_band (e.g. "2-4"|"6-9"),
  evidence {prototype?|real_case_tested?|simulation_only?}, note, date.
- **routing**: asset_id, suggested path on the readiness × vehicle matrix, rationale;
  the committee decision records the chosen path, the cell, the sprint lead and the
  Engine's suggestion at that moment.
- **fit record** (need_validation): the structured Step-3 interview record (see the flow).
- **asset stage / stage events / screening check / park record / sprint + gates**: the flow.
---
## 5. The processing pipeline (the new model, end to end)
### L3.1 — Application decomposition (NOT abstract paraphrase)
From claims/description derive candidate MARKET APPLICATIONS in industry language,
each with an end-customer and use-case. Output:
`{technology_summary, candidate_applications[]{application, end_customer, use_case,
industry_terms[]}}`. The `industry_terms` — never the patent's technical
vocabulary — drive all downstream queries. (Querying with the patent's own words
is the "push without pull" bias the system exists to remove.)
### L3.2 — Four-stream cross-referencing
Per candidate application, fan out (queries from industry_terms):
- **S1 Funding** (Dealroom/Crunchbase, behind interface, mock by default):
  "is capital flowing into this problem now?"
- **S2 Patents/citations** (PATSTAT bulk + EPO OPS live): filing-trend slope,
  forward-citation count + citing-entity type (corporate citation = paradox
  signal), neighbour density.
- **S3 Roadmaps/standards** (curated corpus): industrial/regulatory pull.
- **S4 EU taxonomy** (deterministic): green/digital/critical-tech tags.
Normalise all into evidence_records with provenance. Detect **agreement vs
conflict** across streams (corroboration = strong signal; conflict, e.g. high
funding + crowded class with no citations = licensing/parking signal).
### L3.3 — Need-hypothesis generator (four steps)
1. **Capability → value functions** (what it makes someone earn/save).
2. **Value functions → sector need-types** (recurring needs of that sector).
3. **Company + signals → specific hypothesis.** For companies from the graph,
   combine graph relationship + current public signals + value-chain position to
   produce a FALSIFIABLE need_hypothesis with a strength derived from convergence.
4. **(Validation happens later, in L4/L5 — nothing before it is a need.)**
### L3.4 — Two named company lists (dual-track), graph-prioritised
Per application, produce a **customer list** (firms that have the problem — search
where the problem manifests) and a **producer/licensee list** (firms that would
make/sell it — adjacent producers + forward-citers). Different queries; do not
merge. Cross both against the Relationship Graph: related companies rank to the
top, tagged with relationship type and (behind RBAC) whether a contact exists.
### L4.1 — Dormancy (deterministic, config)
Patents: no active licence/option/spin-off, age 3–10y, fees paid/lapsing.
Project results: ended 1–5y ago, no exploitation since, our org owner/co-owner.
### L4.2 — Ventureability score (transparent, explainable)
Six dimensions {technology_maturity, market_pull, ip_defensibility,
capital_intensity, regulatory_pathway, team_availability}, config weights, every
score shows its dimension breakdown + contributing evidence. **Low coverage is a
signal, not a silent gap:** if too few streams return evidence, re-query with
broadened application terms, then flag "insufficient market evidence — human
review" rather than emitting a confident-looking half-score.
### L4.3 — Sector clustering
Cluster the ranked shortlist by technology class into 2–3 dense veins (themed
sprint waves downstream).
### L4.4 — Routing matrix: readiness × vehicle (Excellence §1.2.4, supersedes the earlier need × TRL axes)
Routing is NOT the score. After the FIT GATE (Step 3) the committee answers two
questions: what evidence or development is needed before a transaction is
justified (readiness), and is an existing or a new company the right exploitation
vehicle? "Readiness is informed by technical maturity but without a universal TRL
threshold."
| | Existing company | New company |
|---|---|---|
| **Ready to pursue a transaction** | Licensing Sprint (6–8 wk) | Venture Sprint (90 d) |
| **Further development required** | Co-development Sprint (4–6 wk) | Maturation Sprint (4–6 wk)* |
plus direct TTO licensing, and park / watch / release when no path is credible.
\* FORGE signposts external funding (EIC Transition, proof-of-market); it does not fund maturation.
The Engine PRE-FILLS the matrix and explains why (vehicle ← the fit records'
adopter roles / ability to license; readiness ← adopter-reported technical gaps,
then the inventor's OWN TRL band — never estimated, rule 5). It stays pending until
the fit gate passes; with no confirmed need it suggests park. The committee picks
the cell and names the sprint lead. Store suggestion AND decision (Engine–committee
agreement is monitored towards 80%; it is not evidence of commercial success).

### The five-step flow (Excellence §1.2) — how every asset moves
Screen → Map adopters → Validate (fit gate) → Decide → Execute (sprint), plus park /
watch / release; "spend little on many assets, much on few". The stage is persisted
and every move is logged (decision log for "Learn"); code refuses a move whose gate
is not met and says what is missing; people make every move.
- **Screen**: dormancy rules + the Engine's proposed reason for inactivity (the
  diagnosis); the TTO confirms status, rights and know-how holder and confirms or
  corrects the reason. Unresolved co-ownership blocks outreach; an unknown reason
  stays open.
- **Map adopters**: customer/end-user and producer/licensee lists, known
  relationships first.
- **Validate**: a structured FIT RECORD (problem, current alternative,
  consequence, performance required, decision-maker, why the asset fits, technical
  gaps; dated; company-confirmed; can trial/buy/license recorded separately).
  Interest, citations or AI-generated needs never pass the gate.
- **Decide**: the matrix above.
- **Execute**: sprints with dated gates (config/sprints.yaml); at each gate the case
  continues, changes route or stops; the final gate records the output achieved.
- **Park / watch / release**: reason, evidence, review date and a testable
  condition for reconsideration; watch re-screened quarterly, capped at 24 months;
  release needs the university's approval; reopening needs new evidence.
The UI is organised around this flow: a pipeline board (one lane per step, each
card showing the one next action and who does it) and an asset page that is a
1–5 stepper with the current step's form open and the Engine's evidence in a
collapsed "see grounding" appendix.
### L5 — Output
Decision-first asset brief, ordered: (1) decision synthesis + suggested route;
(2) transparent score with per-dimension rationale; (3) the two company lists
(related firms on top, contacts hidden by default); (4) validation + TRL status;
(5) open questions for Day-0; (6) coverage indicator / human-review flag. Raw
profile and full evidence go in a collapsed "see grounding" appendix. Committee
dashboard captures routing decisions and later realised outcomes against the
Engine's prediction, feeding a quarterly recalibration with a logged weight trail.
---
## 6. The Relationship Graph — layered population (data pillar)
The graph gives a RELATIONSHIP, not a need — but it is what makes need hypotheses
specific and reachable. Build it in layers (this is a data-sourcing problem, not a
code problem):
- **Layer 0 — public (build first, near-free):** the university's own EU-project
  industrial partners from CORDIS. The only realistic layer for validation sites.
- **Layer 1 — registered:** research contracts, spin-offs, licences via internal
  export/CSV (full pilots, where the university collaborates).
- **Layer 2 — tacit (targeted):** a form for a researcher to add "I know this
  company", only for assets actually entering matching.
- **Contacts:** separate, restricted, lawful-basis-gated; never a default field.
Expose which layers contributed to each company — "how much does matching improve
as the graph gets richer?" is a measured research variable.
---
## 7. Governance & compliance (cross-cutting, verify throughout)
Grounding audit (no unsourced factual sentence escapes); RBAC with the contact
sub-record behind stricter access; full audit log of every generated output + its
sources; prompt-injection hygiene on all LLM inputs; licence-separation test;
GDPR/EU-hosting configuration — the graph raises the GDPR bar because it holds
personal data, so company-level matching must work with contacts hidden.
---
## 8. Task order (thin vertical slices — one per session, tests each)
Foundations / fixes (if not already in the prototype):
- **T1** L2 data model + asset store + evidence_record + provenance.
- **T2** EPO OPS connector (free) → normalise into schema.
- **T3** Deterministic dormancy rules (config) + tests.
- **T4** LLM **application decomposition** (replaces abstract paraphrase) + grounding.
- **T5** Four-stream cross-referencing: S2 → S4 → S3 → S1 (mock) ; agreement/conflict.
- **T6** Ventureability score (transparent) + explainability + **coverage-as-signal**.
- **T7** Sector clustering.
- **T8** Decision-first output/brief (decision synthesis first; raw profile collapsed).
New capability — need-matching, graph, routing:
- **T9** Governance/privacy scaffolding for the graph (RBAC, contact isolation, GDPR).
- **T10** Relationship Graph model + **Layer-0 CORDIS connector** + entity resolution.
- **T11** Need-hypothesis generator (the four-step chain, falsifiable output).
- **T12** Two dual-track company lists + graph prioritisation.
- **T13** Validation capture (company need) + inventor TRL micro-check record.
- **T14** Routing (now the readiness × vehicle matrix of Excellence §1.2.4; pending until the fit gate).
- **T15** Need-matching view + decision/outcome capture + quarterly recalibration.
- **T16** Governance hardening pass (grounding audit, licence-separation, audit log).
- **T17** Five-step flow from the Excellence section: gated stages, TTO screening,
  fit record + fit gate, committee matrix, sprints with gates, park/watch/release,
  and the flow-first UI (pipeline board + asset stepper). Done; extend, don't rebuild.
- **T18** Renewal decisions (renew / narrowed / let lapse / release, config/renewal.yaml),
  new-IP light track (day-zero brief, filing decision, owner + next step), and the
  Matching Workspace (Need / Capability / Match, confidential disclosures, registers).
  Done; extend, don't rebuild.
- **T19** Benchmark-driven UI (docs/ux-benchmark.md): sidebar shell; "My work" queue per role
  (deadline risk, snooze, FYI); portfolio table with saved views and non-stage bulk actions;
  renewals page; two-column asset page (blocking vs "to complete"); Workspace triage.
  Next-action state and "stuck" (config/worklist.yaml) stay two separate signals. Done.
- **T20** CSV import from the university's systems (config/import.yaml, docs/import/): portfolio →
  grounded assets (re-import by case reference updates; publication number links EPO assets) and
  relationships → graph Layer 1 (personal-data columns refused). Preview with per-line errors, then
  all-or-nothing apply; development accepts synthetic/public only. Done.
- **T21** Graph Layer 2 — "I know this company" on the asset page (config/tacit.yaml: open only
  while the asset is entering matching). Records a tacit tie signed by the reporter + a weak lead
  on the chosen list (survives re-generation); no personal data; "to verify" until someone else
  (verify_tie) confirms it. Done.
- **T22** One "Add asset" entry (EPO number · document · CSV · form). Upload reads the patent front
  page (INID codes, publication number, kind code) and shows a review page before saving: fields
  left as read are grounded to the file with their snippet, typed ones to the reviewer; a named
  publication number offers the EPO record or flags the asset already in the portfolio. Done.
- **T23** LLM reading of deliverables / theses / project results at upload (patents stay on INID rules):
  every value must quote the document verbatim (names in the quote, year in the quote, title/abstract
  copied) or it is dropped and listed; no TRL, no contact details; document fenced as untrusted; EU-hosting
  policy checked; no key → headings only, said on the page. Feeds the same review page. Done.
- **T24** S1 without a Dealroom licence: (a) EU public R&I funding from the CORDIS open-data export
  (`forge public-funding load`, CC BY) → `public_funding_eu` / `eic_funding_eu`, one linked evidence per
  project, own corroboration indicator (agrees only when strong) and own market_pull weight — never added
  to private capital; (b) the Crunchbase-via-Apify route was built and then switched off (ToS risk);
  licence class `licensed_crunchbase` stays reserved; (c) mock
  funding labelled "synthetic demo data" everywhere it travels. Done.
Reliability plan (docs/reliability-plan.md) — make each capability checkable and measured in use:
- **T25** Asset dossier: several dated documents per asset (public/internal/confidential), read into
  dated, quoted facts (performance, limits, prototype, cost, team, rights, history events). Done: Dossier tab
  (config/dossier.yaml, permission `dossier`); each fact keeps its verbatim quote (numbers, company, year
  checked against it, else dropped/undated and listed); no TRL, no contacts; Engine vs person attribution;
  rejected facts kept for precision; confidential documents only for owner + view_confidential; audited.
- **T26** Technology assessment card (function, demonstrated performance, advantages, limits, missing evidence).
  Done: card on the asset page; function/advantages/limits read by the Engine from the asset text + dossier,
  each quoted (an advantage must name the alternative, in the quote; "claimed" by a patent vs "reported" by
  a test); performance only from dossier facts; missing evidence = config/assessment.yaml checklist on the
  record (incl. the inventor's TRL check, never estimated); lines rejectable; confidential sources hidden; audited.
- **T27** Applications with the requirement gap (current solution, minimum performance, gap; unsourced
  requirement = "assumed — to verify"); attribution Engine vs person. Done: Opportunities tab; per application the
  Engine drafts process, problem, current solution + limits, value and the minimum requirement (metric,
  threshold, unit, direction); an item is "sourced" only if its quote is in the asset text, a dossier
  document or an S3-linked roadmap, carries its numbers and speaks of it — else "assumed — to verify";
  gap computed vs dossier performance every time; inventors' application vs beyond (quote from the
  inventors' texts only); a person sets the requirement (document quote or interview) and rejects an
  application — a redraft never overwrites either; company-confirmed fit-record requirements listed; audited.
- **T28** Company discovery beyond the graph: CORDIS for-profit participants + neighbouring-patent
  applicants, each with a role and a linked reason; model-memory companies not accepted. Done: "Beyond the
  university's network" on the Companies tab (config/discovery.yaml); CORDIS export now keeps PRC participants
  (company level only) and the EPO OPS biblio search gives corporate applicants (universities, individuals and
  the asset's owners excluded); graph companies recognised and ranked first; every candidate links its project
  / patent; no LLM; a person promotes (weak lead, survives list regeneration) or dismisses (not re-proposed); audited.
- **T29** Dormancy diagnosis on ten causes (for/against evidence, confidence, surmountable, check). Done:
  src/forge/causes.py + config/causes.yaml layered over the nine barrier rules (unchanged): technical, economic,
  market, application, IP, team, timing, visibility, resources, information gap; each with evidence for/against
  (barriers, quoted dossier facts, sourced requirement gaps, company-confirmed interviews, TTO screening — a
  person weighs 2), context, a fixed-rule confidence, surmountable/structural and the check; no record ≠ evidence;
  "unknown" counted into the information gap; "Why dormant" tab, screening may name a cause, /diagnosis tally;
  causes frozen in diagnosis snapshots as cause:<id> for T32.
- **T30** Prioritisation that tells assets apart: Advance / Investigate / Park / Release candidate,
  asset-level factors, capacity-constrained shortlist with reasons. Done: src/forge/priority.py +
  config/priority.yaml; eight factors on [0,1] each naming its record (sourced performance gap, prototype /
  field test, TTO rights, residual life, know-how holder, T29 surmountability, sourced companies weighted
  confirmed > graph tie > public, market_pull); weighted mean over KNOWN factors only + coverage; fixed rules
  (low coverage → Investigate, structural cause blocks Advance, little life + no confirmed need → Release);
  the most decisive missing piece = the unknown factor that could flip it; priority card on the asset page;
  /priorities shortlist with a capacity line, first-out reason and "too close to call"; frozen in snapshots.
- **T31** Evaluation mode "as of" a date across all sources + leak tests + run manifest + Asset
  Assessment Report (A–E). Split in two. **T31a done**: src/forge/evaluation.py (`forge evaluate`, "Evaluate as of"
  on the priority card, /asset/{id}/evaluation/{run} + JSON); one rule — an input is admitted only if dated on or
  before the cut-off (documents/facts by their date, interviews by interview date, graph ties by start date,
  public companies by their project/patent date, stream evidence by content date or retrieval, scores by when
  computed); undated inputs, current-status fields and later verdicts left out; ledger of every admission and
  exclusion; leak check (admitted dates + any later date/year in the result text) — a leaking run is never stored;
  manifest (engine version, config hashes, prompt versions, models behind admitted inputs = contamination risk,
  source counts); confidential documents count but are never quoted in a run; table evaluation_run (0026).
  **T31b done**: src/forge/replay.py — streams re-queried as of the cut-off from the stored profile's terms
  (CORDIS by project start, S3 only with a `published` date ≤ cut-off, EPO OPS with `pd<=` + citations by date,
  S4 deterministic; private/mock funding never replayed; the profile is a declared exception = contamination
  risk); market pull known again in past runs; optional contamination probe (LLM asked what it knows; manifest
  only, never the result); src/forge/output/report.py — FORGE Asset Assessment Report A–E (technology, diagnosis,
  applications, companies, recommendation; every line with its source or "assumed — to verify") for today
  (/asset/{id}/report + .md), for a run (built only from what it admitted) and as a blank template for a person
  (/report/template.md); `forge evaluate --report --probe --no-replay`. Not yet: H2020/FP7 CORDIS exports.
- **T32** Usefulness measured in ordinary use. Done: src/forge/usefulness.py + config/usefulness.yaml, /usefulness
  page (+ .json, sidebar "Usefulness"), `forge usefulness [--json]`; from kept records only: companies by proposer
  (Engine graph / Engine public, promoted / person) → company-confirmed fit record and confirmed need; Workspace
  matches by proposer; Engine applications inventors' vs beyond → confirmed (interview requirement) / rejected;
  diagnosis frozen BEFORE the TTO screening vs the reason the TTO named (barrier or its cause) + misses; rank
  metrics vs later terminal outcomes (priority + ventureability AUC with fixed-seed bootstrap interval, Advance /
  Park-Release precision, Engine–committee agreement) using only snapshots/decisions dated before the outcome;
  days intake → first confirmed need (waiting assets counted apart). Every rate with Wilson interval + n, "too few
  to judge" below min_sample; each recalibration run stores the numbers (recalibration_log.usefulness, 0027).
Production track (reliability plan, "before any real data"):
- **T33** Sign-in and the production guard. Done: governance.yaml `auth` (demo = public synthetic demo, no login;
  accounts = personal accounts); src/forge/auth.py (scrypt hashes, random session token stored only as SHA-256,
  lockout after N failures, forced own password at first sign-in, role change / disable / reset sign out, last admin
  kept, access log auth_event — no e-mail, no IP, no password); web middleware (every page signed in, role from the
  account never from FORGE_ROLE, cross-site POST refused, same-site redirects only), /login, /account/password,
  /admin/users; `forge user …` (password from env or prompt, never argv) + `forge user bootstrap` (entrypoint);
  src/forge/production.py: production_eu refuses 'demo' auth at config load and the web app refuses to start
  unless EU hosting is enforced with an EU LLM endpoint, Secure cookies, lawful basis for contacts, a database;
  `forge production-check` adds the admin count and the items only people confirm (DPAs, DPIA, confidentiality,
  HTTPS). docs/production.md. Tables 0028. Not yet: SSO (SAML/OIDC), two-factor.
- **T34** Retrospective pilot kit. Done: src/forge/pilot.py + config/pilot.yaml, docs/pilot.md + CSV template; a CSV
  of past cases (asset, assessment date, terminal outcome, outcome date ≥ min_gap_days later, outcome source) checked
  line by line; registration freezes cases + config hashes + a seeded stratified calibration/test split before any run;
  calibration re-runnable (outcomes visible); freeze (re-freeze only before the test starts); test runs once per case,
  refused if any config file differs from the frozen hashes; test outcomes hidden until every test case was attempted;
  outcome never on the asset (T31 as-of evaluation); blind expert calls (role `expert`, page without outcomes/runs,
  not overwritable, non-blind or post-reveal calls excluded); report per group: AUC with bootstrap interval, AUC
  without probe-contaminated cases, Advance / Park-Release precision (Wilson), expert precision + agreement; /pilots,
  /pilot/{id} (+ report.md), /pilot/{id}/expert; `forge pilot list|import|freeze|run|expert|report`. Tables 0029.
- **T35** Free market signals beyond Dealroom: (a) S5 public procurement from TED. Done: src/forge/streams/s5_procurement.py +
  config/streams.yaml `s5_procurement` (TED Search API v3, anonymous, reuse under Decision 2011/833/EU; FORGE_TED=0 or
  enabled: false switches it off); query = each industry term in the procedure title + description (not full text:
  ~4x noise) + publication-date window ending at as-of, read in pages of 250; universities/research bodies as buyers
  counted apart (any language/script; hospitals stay buyers); corrigenda left out; window re-checked locally; one linked
  evidence per notice (tender / award / planned purchase), derived counts only; API covers notices from Dec 2016 → earlier window
  shortened, a window ending earlier "not measurable" (never zero); POSITIVE-ONLY: zero tenders adds nothing to
  market_pull, never lowers stream coverage, indicator public_demand "none — not evidence against"; own weight in
  market_pull (procurement_weight / procurement_reference); replayed as of the cut-off with each notice in the ledger.
  (b) EEN technology requests: no public API or reuse terms → no connector; the TTO enters relevant requests as Needs
  with source `een_request` (profile reference required, validated on entry); /usefulness shows, per Need source,
  validated Needs that reached a decided direction or beyond (Wilson). Public company registers checked, not built
  (no activity description to match on, licence not confirmed — see docs/reliability-plan.md).
- **T36** One signal, plain words. Done: the Engine's recommendation (Advance / Investigate / Park / Release candidate
  + share of factors known) is the one per-asset signal on the Portfolio ("Engine suggests", replaces Score + Market),
  the Shortlist and the asset page's "Engine's reading"; ventureability stays in the "see grounding" appendix.
  Priority gains a plain headline, the two strongest and the weakest known factor; Factor.says = plain wording (record
  pointer kept in basis, shown on hover); scoring.describe_market_pull turns the market_pull rationale into words (tested
  against the real format); "To find out next" links to the place on the asset page where it is filled (ANCHORS).
- **T37** A shorter asset page. Done: missing evidence folds into one line (n of 9 in place · what to ask) with the
  list and a "Copy the questions" text for the inventor behind it; the renewal card stays compact (deadline +
  suggestion) until config/renewal.yaml `expand_within_days` (30), then opens with the form and the warning border;
  need hypotheses show one line that keeps "Hypothesis:" (rule 4) with the falsification test behind a click.
- **T38** Navigation and words. Done: sidebar "Analysis" group (Why dormant?, Usefulness, Pilot) folded for day-to-day
  roles, open for config/ui.yaml `analysis_open_for` and on its own pages (navigation only — permissions unchanged);
  config/glossary.yaml = plain meaning of each term, shown on hover (`term()` → dotted <abbr>, escaped) on the stepper,
  graph layers and "known", and listed on /glossary (sidebar); wider asset titles on the Portfolio.
  Demo upkeep: `forge seed --reset-once TOKEN` / env FORGE_RESET_DEMO rebuilds the synthetic demo once per token
  (kept in table app_marker, 0030), so a host restart never wipes the demo again.
- **T39** IP check (from "Day One — Valutazione IP"). Done: src/forge/ipcase.py + config/ipcase.yaml, docs/ip-check.md; one
  case per decision (acquire · file · make/sell · price) on an asset: product versions (never edited, a change = new version),
  activities per country, rights (registered holder vs who can grant, terms, funded-project agreements, code/data, secrets),
  comparisons element by element (both quotes checked by code, else suspended; dependent claims include parents; alternatives
  = one element; numeric ranges computed), prior art by date (Art. 54(2) / 54(3) + 56 EPC, never combined for novelty), FTO
  table per country (status + check date + expiry, search age, 18 unpublished months), design-around, with/without price with
  third-party royalty and break-even. Open points recomputed every time: each names the document to ask for and whom; the first
  = the next question. Targeted reopening on a new version / country / right; decision by the committee keeps what was open.
  Engine proposal of a comparison in two passes (second looks for counter-evidence), src/forge/enrichment/claim_compare.py;
  biblio + claims by number from EPO OPS (number only is sent). Never closes an FTO check. Permissions ip_case / ip_review
  (role ip_counsel) / decide; confidential cases. Tables 0031. Not yet: register status feeds,
  original files with page coordinates + OCR, separate Day One / fund spaces, comparison of review times, portfolio value.
- **T40** EPO search inside the IP check. Done: src/forge/epo_search.py + config/ipcase.yaml `epo_search`, page
  /ip-check/{id}/epo-search; a person writes concepts (synonyms per line, optional classes; the Engine can suggest them),
  sees the exact queries, confirms they reveal nothing confidential, only then they are sent; queries = every concept, then
  one missing (prior art stops 24 months after the relevant date), plus documents cited in / citing our own patent;
  results by family, ordered by a stated reason (cited > all concepts > one missing), prior art sorted by the T39 date rules;
  each family waits for a person: add (claims + family publications read from EPO) or exclude with a reason (kept for the same
  version, shown again for a new one); known documents not found = the check on the query; failed queries and unread results
  are recorded; an Engine search never closes FTO (titles and abstracts only) and its concepts wait for the IP counsel;
  family publications say which register to check, never a legal status. Tables 0032. Not tried live yet (no EPO access from
  the development sandbox). Not yet: articles and theses, full-text / semantic search, national registers.
- **T41** Bulk screening of EU health results from CORDIS. Done: src/forge/screening.py + config/screening.yaml, docs/screening.md,
  page /screening ("EU results"), `forge screening load|read|audit|export`, FORGE_SCREENING=1 at start-up (once per database); H2020
  Societal Challenges + Horizon Europe Pillar II, health part or medical EuroSciVoc field; exports streamed row by row (rows broken by
  an unprotected ';' repaired, unreadable ones counted); one record per project with a Result Card by fixed word rules, no LLM:
  result type, delivered outputs, clinical level C0–C5 (Engine never above C4), maturity words, rights/data/regulatory flags,
  exploitation signs, suggested route, open questions; every signal with verbatim quote, source and confidence (plan only = low);
  the project's public summary read on request, only "work performed" (context and expected impact are intentions); set aside
  with a reason, never deleted; date order, not a ranking; no owner, eligibility, TRL, regulatory class, people or contacts;
  triage by a person (keep / exclude + coded reason / more information, route, next action), kept → asset (owner left empty);
  random audit sample with fixed seed: share worth keeping + Engine agreement (Wilson) against the proposal seen at the review;
  a reload never touches what people wrote. Permission `screening`. Tables 0033. Not yet: challenge matching, readiness classes, Opportunity Note, regional view.
- **T42** EU result platforms in the screening. Done: src/forge/screening_listings.py + config/screening.yaml `platforms` / `listings`;
  the Funding & Tenders Portal's public search API (index SEDIA_HORIZON, the public key both sites use, not in the API's documentation)
  gives the pages on the Horizon Results Platform and on the EU Innovation Platform (market results moved there in June 2026), matched by
  project number; stored: page number, link, dates, the Commission's Innovation Radar mark ('noShow' respected); partners' texts, needs and
  account names are neither asked for nor stored (reuse needs the partners' agreement); all-or-nothing read; a page is a lead: adds a question,
  never changes type, clinical level or route; Innovation Radar's site refuses automated reading → never fetched, people add links on the card
  or by CSV (address checked against the three platforms, only project_id and url read), kept across reloads; view / funnel / CSV columns;
  `forge screening platforms [--csv F] [--max-age-days N]`, "Check now", weekly at start-up with FORGE_SCREENING=1. Migration 0034.
- **T43** Results map over every cluster + partners' needs template. Done: src/forge/results_map.py + config/results_map.yaml,
  docs/results-map.md, page /results ("EU results map"), Excel export; the CORDIS load also keeps the finished projects of the other
  parts that have a public partner (scope `cross`; the health screening of T41 is unchanged); one row per candidate result
  (table screening_result, 0035), only from delivered outputs and the reported "work performed" (never the plan), fixed word rules,
  verbatim quote + link, versions of the same thing merged; health use = programme part, CORDIS medical field or quoted health words;
  a TRL only when the project writes one, quoted ("planned" from the plan); no owner, eligibility or ranking; a person confirms /
  rejects (coded reason) / renames / adds with a link, kept across reloads; random check sample of 100 with fixed seed (Wilson);
  `forge screening read --area all` (health first, resumable, FORGE_SCREENING_READ=1), `forge screening map --out F`;
  partners' template from config/health_needs.yaml (five groups, evidence grade, source required, organisations and roles only, check
  column, counts by group), src/forge/health_needs.py, /health-needs-template.xlsx, `forge needs-template --out F`. Not yet: import of the
  filled templates into a needs catalogue, matching needs with results (needs a model that quotes its sources), one-page opportunity card.
---
## 9. Test fixtures
Public patent **US10041971B2** (diamond NV-centre scanning sensor) is the standard
fixture — a real case where a naive profiler returned mostly n/a (proving why
application decomposition is needed). Use a SYNTHETIC relationship graph (invented
companies/relationships); never real contact data in dev.
---
## 10. The real bottleneck (not solved by code — keep visible)
Procuring the Dealroom/PATSTAT licences; keeping access to each university's
IP-management system (the least standardised connector); curating the S3 corpus;
assembling the relationship graph beyond Layer 0; and CALIBRATING scoring weights
with the human committee. Build everything on synthetic/public data first; connect
real, confidential sources only under GDPR/EU-hosted protocols.
---
## 11. How to work with Claude Code
Read the existing codebase before each task; reuse what's there; one task per
session; deliver code + passing tests; commit between tasks. If a task is bigger
than a session, split it and say so. Before starting, confirm current Claude Code
setup (install, runtime requirements, repo connection) against the official
Anthropic documentation — setup details change.
