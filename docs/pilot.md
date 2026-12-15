# Retrospective pilot (T34)

The question: **had FORGE been used back then, would its call have matched what really
happened?** Past cases with a known outcome are assessed *as of* a date before that
outcome. The Engine never sees the outcome: it is stored on the pilot case, not on the
asset. The evaluation admits only inputs dated on or before the assessment date (T31:
leak check, ledger, contamination probe).

Real cases are confidential university data. They belong only in a **production
instance** (`docs/production.md`), never in the demo.

## 1. Choose the cases (before looking at anything)

- **How many.** Aim for 20–30 cases; 10 is the minimum. Include at least 3 good and
  3 bad outcomes (`config/pilot.yaml`). Fewer cases give intervals too wide to say
  anything.
- **Which outcomes.** Mix good outcomes (licensed, spin-off, sold, option exercised,
  co-development) with bad ones (abandoned, lapsed, released, no interest found). Cases
  still in progress are not tests.
- **Avoid the famous successes.** Do not take only cases everyone knows: they flatter
  the test, and the language model may already know them.
- **Assessment date.** The moment the asset was dormant and a decision could have been
  taken. It must be before anything that announced the outcome (talks, option, licence,
  lapse), and at least 30 days before the outcome.
- **Outcome source.** A verifiable record: a board decision, a contract, the patent
  register.
- **Import the assets first.** Every asset must already be in the portfolio, through the
  portfolio CSV import or the EPO number. Import its dossier documents with their real
  dates, because the evaluation only admits what is dated before the assessment date.

Template: `docs/pilot/cases-template.csv`. The `asset` column takes an asset id, the
case reference from the portfolio import, or a publication number.

## 2. Register

**Pilot → New pilot**, or `forge pilot import "Name" --file cases.csv`.

The file is checked line by line; nothing is saved until it is clean. Registration
records three things before anything runs:

- the cases;
- the configuration in force (file hashes);
- a seeded random split into a **calibration** group and a **test** group, stratified
  so each group has good and bad outcomes in proportion.

The split never changes afterwards.

## 3. Calibrate

Run the calibration group as often as needed (**Run calibration group**, or
`forge pilot run ID --group calibration`). Its outcomes are visible, so the committee
can tune the weights and thresholds in the config files. Tick **contamination probe**
to record, for each case, whether the model already knows the case.

## 4. Freeze

**Freeze the configuration** (`forge pilot freeze ID`) records the configuration file
hashes and shows which files were tuned since registration. You may freeze again until
the test group starts; after that, the configuration is locked.

## 5. Test, once

**Run test group** (`forge pilot run ID --group test`) runs each test case once, and is
refused if any configuration file differs from the frozen one. The test outcomes stay
hidden until every test case has run. A case that cannot run is reported as failed, not
waited for.

## 6. Blind expert

Give someone the `expert` role. Their page (**Pilot → Give blind calls**) shows only the
case and its assessment date. They do not see the outcome, the source or the Engine's
assessment. They record one call per case (advance / investigate / park / release),
which cannot be changed afterwards. The blank A–E template is linked for their notes.

A call is left out of the comparison if either of these is true:

- the expert did not confirm they did not know the outcome;
- the call was entered after the test outcomes were shown.

CSV alternative:

```
forge pilot expert ID --file calls.csv --blind --expert NAME
```

with columns `asset, recommendation, note`.

## 7. Read the report

The report is on the pilot page and in the downloadable `.md` file
(`forge pilot report ID`). For each group it gives:

- **AUC.** The chance that a good outcome was scored above a bad one (0.5 = chance),
  with a bootstrap interval.
- **AUC without the contaminated cases.** The same figure, leaving out the cases the
  model may already know.
- **Engine precision.** How many "Advance" calls ended well, and how many
  "Park / Release" calls ended badly (Wilson intervals).
- **Expert comparison.** The same two figures for the expert's calls, and how often the
  Engine and the expert agree.
- **Case table.** Every case, with a link to its evaluation run (ledger, manifest).

**Judge only on the test group.** The calibration group shows how well the tuning fits
the cases it was tuned on, which says little.

## Limits

- **Patchy history.** Historical records are incomplete. Documents without a date are
  left out, so old cases are often "too little known to score". That is a finding about
  the records, not a failure of the test.
- **Self-fulfilling outcomes.** If past decisions followed advice similar to the
  Engine's, outcomes partly reflect those decisions.
- **Contamination.** The contamination probe only *detects* a model that already knows a
  case. Only prospective use removes the problem.
