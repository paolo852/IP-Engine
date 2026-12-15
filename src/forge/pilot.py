"""Retrospective pilot (T34): does the Engine's call match what really happened?

The protocol, enforced by code so it cannot be bent without leaving a trace:

1. **Cases** — a CSV of past cases: the asset, an assessment date before anything
   happened, the known outcome, its date and its source (decision, contract, register).
   Only terminal outcomes; the assessment date must precede the outcome by
   ``min_gap_days``; each asset once; enough good AND bad cases.
2. **Registration** — before anything runs: the cases, the configuration in force
   (hashes) and a seeded, stratified split into a *calibration* group and a *test*
   group. Registered once; never changed.
3. **Calibration** — runs on the calibration group as often as wanted while the
   committee tunes weights and thresholds (config files, rule 3). Their outcomes are
   visible: that is what calibration is for.
4. **Freeze** — the configuration is fixed (hashes recorded). Allowed until the first
   test run; after that it is locked.
5. **Test** — one run per test case, refused unless the configuration on disk is
   exactly the frozen one. Test outcomes stay hidden until every test case has run.
6. **Report** — on each group: rank quality (AUC with a bootstrap interval), the
   Advance and Park/Release calls against outcomes (Wilson intervals), cases the model
   may already know (contamination probe) and the AUC without them, and the blind
   expert's calls against the same outcomes. Report only: people decide.

The Engine never reads the outcome: it is stored on the pilot case, not on the asset,
and the evaluation admits only inputs dated on or before the assessment date (T31).
"""

from __future__ import annotations

import csv
import io
import random
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db.models import Asset, EvaluationRun, Pilot, PilotCase
from .evaluation import EvaluationError, config_hashes, evaluate
from .usefulness import auc_interval, wilson

GROUPS = ("calibration", "test")
RECOMMENDATIONS = ("advance", "investigate", "park", "release")


class PilotError(ValueError):
    """A protocol step refused; the message says why."""


# -- config --------------------------------------------------------------------------
def load_pilot_config(path: str | Path = "config/pilot.yaml") -> dict:
    from .config import ConfigError, _read_yaml

    d = dict(_read_yaml(str(path)) or {})
    try:
        d["test_share"] = float(d.get("test_share", 0.5))
        d["min_cases"] = int(d.get("min_cases", 10))
        d["min_per_class"] = int(d.get("min_per_class", 3))
        d["min_gap_days"] = int(d.get("min_gap_days", 30))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"pilot config values must be numeric: {exc}") from exc
    if not 0.2 <= d["test_share"] <= 0.8:
        raise ConfigError("pilot test_share must be between 0.2 and 0.8")
    good, bad = list(d.get("good_outcomes") or []), list(d.get("bad_outcomes") or [])
    if not good or not bad or set(good) & set(bad):
        raise ConfigError("pilot needs distinct, non-empty good_outcomes and bad_outcomes")
    d.update(good_outcomes=good, bad_outcomes=bad,
             positive_recommendations=list(d.get("positive_recommendations") or ["advance"]),
             negative_recommendations=list(d.get("negative_recommendations") or ["park", "release"]),
             columns=dict(d.get("columns") or {}))
    for need in ("asset", "as_of", "outcome", "outcome_date", "outcome_source"):
        d["columns"].setdefault(need, [need])
    return d


def outcome_class(outcome: str, cfg: dict) -> str | None:
    return "good" if outcome in cfg["good_outcomes"] else "bad" if outcome in cfg["bad_outcomes"] else None


# -- 1. cases ------------------------------------------------------------------------
@dataclass
class CaseRow:
    line: int
    reference: str
    asset: Asset
    as_of: date
    outcome: str
    outcome_date: date
    outcome_source: str


@dataclass
class CasePreview:
    rows: list[CaseRow] = field(default_factory=list)
    issues: list[tuple[int, str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # whole-file problems

    @property
    def ok(self) -> bool:
        return not self.issues and not self.problems and bool(self.rows)

    def counts(self, cfg: dict) -> dict:
        out = {"good": 0, "bad": 0}
        for r in self.rows:
            out[outcome_class(r.outcome, cfg)] += 1
        return out


def _find_asset(session: Session, ref: str) -> Asset | None:
    from .importer import _existing_by_publication, _existing_by_reference

    try:
        a = session.get(Asset, uuid.UUID(ref))
        if a is not None:
            return a
    except ValueError:
        pass
    return _existing_by_reference(session, ref) or _existing_by_publication(session, ref)


def _date(v: str) -> date:
    return date.fromisoformat(v.strip())


def preview_cases(session: Session, raw: bytes, cfg: dict, *, today: date | None = None) -> CasePreview:
    today = today or date.today()
    pv = CasePreview()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pv.problems.append("the file is not UTF-8 text")
        return pv
    try:
        dialect = csv.Sniffer().sniff(text.splitlines()[0] if text else ",", delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    rows = list(reader)
    if not rows:
        pv.problems.append("the file is empty")
        return pv
    header = [h.strip().lower() for h in rows[0]]
    idx = {}
    for key, names in cfg["columns"].items():
        idx[key] = next((header.index(n.lower()) for n in names if n.lower() in header), None)
    missing = [k for k, i in idx.items() if i is None]
    if missing:
        pv.problems.append("missing column(s): " + ", ".join(missing))
        return pv
    seen: dict = {}
    for n, cells in enumerate(rows[1:], start=2):
        if not any(c.strip() for c in cells):
            continue
        cell = lambda k: cells[idx[k]].strip() if idx[k] < len(cells) else ""  # noqa: E731
        problems = []
        ref = cell("asset")
        asset = _find_asset(session, ref) if ref else None
        if not ref:
            problems.append("no asset given")
        elif asset is None:
            problems.append(f"asset {ref!r} is not in the portfolio (import it first)")
        dates = {}
        for k in ("as_of", "outcome_date"):
            try:
                dates[k] = _date(cell(k))
            except ValueError:
                problems.append(f"{k.replace('_', ' ')} must be a date YYYY-MM-DD")
        outcome = cell("outcome").lower().replace(" ", "_")
        if outcome_class(outcome, cfg) is None:
            problems.append(f"outcome {outcome or '—'!r} is not a terminal outcome "
                            f"({', '.join(cfg['good_outcomes'] + cfg['bad_outcomes'])})")
        source = cell("outcome_source")
        if not source:
            problems.append("say where the outcome comes from (decision, contract, register…)")
        if len(dates) == 2:
            gap = (dates["outcome_date"] - dates["as_of"]).days
            if gap < cfg["min_gap_days"]:
                problems.append(f"the assessment date must be at least {cfg['min_gap_days']} days before "
                                "the outcome")
            if dates["outcome_date"] > today:
                problems.append("the outcome date is in the future")
        if asset is not None:
            if asset.id in seen:
                problems.append(f"the same asset is already on line {seen[asset.id]}")
            seen.setdefault(asset.id, n)
        if problems:
            pv.issues.extend((n, p) for p in problems)
            continue
        pv.rows.append(CaseRow(n, ref, asset, dates["as_of"], outcome, dates["outcome_date"], source))
    c = pv.counts(cfg)
    if len(pv.rows) < cfg["min_cases"]:
        pv.problems.append(f"{len(pv.rows)} valid case(s); a pilot needs at least {cfg['min_cases']}")
    if min(c.values()) < cfg["min_per_class"]:
        pv.problems.append(f"{c['good']} good / {c['bad']} bad outcome(s); at least {cfg['min_per_class']} "
                           "of each are needed, or the test says nothing")
    return pv


# -- 2. registration -----------------------------------------------------------------
def split_cases(rows: list[CaseRow], cfg: dict, seed: int) -> dict:
    """Stratified, seeded: the same cases and seed always give the same groups."""
    rng = random.Random(seed)
    groups: dict = {}
    for cls in ("good", "bad"):
        ids = sorted(str(r.asset.id) for r in rows if outcome_class(r.outcome, cfg) == cls)
        rng.shuffle(ids)
        n_test = max(1, round(len(ids) * cfg["test_share"]))
        for i, aid in enumerate(ids):
            groups[aid] = "test" if i < n_test else "calibration"
    return groups


def register_pilot(session: Session, *, name: str, preview: CasePreview, cfg: dict, by: str,
                   config_dir: str = "config", seed: int | None = None) -> Pilot:
    if not preview.ok:
        raise PilotError("fix the file first: " + "; ".join(preview.problems
                                                             + [f"line {n}: {p}" for n, p in preview.issues][:5]))
    if not (name or "").strip():
        raise PilotError("give the pilot a name")
    seed = seed if seed is not None else random.SystemRandom().randrange(1, 10 ** 6)
    groups = split_cases(preview.rows, cfg, seed)
    now = datetime.now(timezone.utc)
    reg = {"registered_at": now.isoformat(), "registered_by": by, "seed": seed,
           "config_sha256": config_hashes(config_dir), "test_share": cfg["test_share"],
           "counts": {g: {cls: sum(1 for r in preview.rows if groups[str(r.asset.id)] == g
                                   and outcome_class(r.outcome, cfg) == cls) for cls in ("good", "bad")}
                      for g in GROUPS},
           "rule": "split before any run; test group only with the frozen configuration; test outcomes "
                   "hidden until every test case has run"}
    p = Pilot(name=name.strip(), seed=seed, registration=reg, created_by=by)
    for r in preview.rows:
        p.cases.append(PilotCase(asset_id=r.asset.id, reference=r.reference, as_of=r.as_of, outcome=r.outcome,
                                 outcome_date=r.outcome_date, outcome_source=r.outcome_source,
                                 group=groups[str(r.asset.id)]))
    session.add(p)
    session.commit()
    return p


# -- 3–5. calibration, freeze, test --------------------------------------------------
def group_cases(pilot: Pilot, group: str) -> list[PilotCase]:
    return [c for c in pilot.cases if c.group == group]


def test_started(pilot: Pilot) -> bool:
    return any(c.ran_at for c in group_cases(pilot, "test"))


def test_complete(pilot: Pilot) -> bool:
    """Every test case has been attempted (a failed one is reported as failed, not waited for)."""
    cases = group_cases(pilot, "test")
    return bool(cases) and all(c.ran_at for c in cases)


def config_drift(pilot: Pilot, config_dir: str = "config") -> list[str]:
    """Config files that differ from the frozen ones (empty = identical)."""
    if not pilot.frozen_hashes:
        return ["not frozen yet"]
    now = config_hashes(config_dir)
    names = set(now) | set(pilot.frozen_hashes)
    return sorted(n for n in names if now.get(n) != pilot.frozen_hashes.get(n))


def freeze(session: Session, pilot: Pilot, *, by: str, config_dir: str = "config") -> None:
    if test_started(pilot):
        raise PilotError("the test group has already run: the configuration is locked")
    pilot.frozen_hashes, pilot.frozen_by = config_hashes(config_dir), by
    pilot.frozen_at = datetime.now(timezone.utc)
    session.commit()


def run_group(session: Session, pilot: Pilot, group: str, *, by: str, eval_cfgs: dict, config_dir: str = "config",
              replay: dict | None = None, probe_llm=None, today: date | None = None) -> dict:
    """Run the evaluation as of each case's date. Calibration may re-run; test runs once, frozen."""
    if group not in GROUPS:
        raise PilotError(f"group must be one of {GROUPS}")
    if group == "test":
        drift = config_drift(pilot, config_dir)
        if drift == ["not frozen yet"]:
            raise PilotError("freeze the configuration before running the test group")
        if drift:
            raise PilotError("the configuration changed since it was frozen: " + ", ".join(drift))
    done = failed = skipped = 0
    for c in group_cases(pilot, group):
        if group == "test" and c.run_id:
            skipped += 1  # one run per test case
            continue
        try:
            run = evaluate(session, c.asset, as_of=c.as_of, config_dir=config_dir, by=by, today=today,
                           replay=replay, probe_llm=probe_llm, **eval_cfgs)
            c.run_id, c.run_error = run.id, None
            done += 1
        except EvaluationError as exc:
            c.run_error = str(exc)[:500]
            failed += 1
        except Exception as exc:  # noqa: BLE001 - a source down must not stop the other cases
            session.rollback()
            c.run_error = f"could not run: {exc}"[:500]
            failed += 1
        c.ran_at = datetime.now(timezone.utc)
        session.commit()
    if group == "test" and test_complete(pilot) and pilot.revealed_at is None:
        pilot.revealed_at = datetime.now(timezone.utc)
        session.commit()
    return {"ran": done, "failed": failed, "skipped": skipped}


def eval_cfgs_from(config_dir: str, diagnosis_cfgs: dict) -> dict:
    from .causes import load_causes_config
    from .priority import load_priority_config

    return {"diagnosis_cfgs": diagnosis_cfgs, "causes_cfg": load_causes_config(f"{config_dir}/causes.yaml"),
            "priority_cfg": load_priority_config(f"{config_dir}/priority.yaml")}


def outcomes_visible(pilot: Pilot, group: str) -> bool:
    return group == "calibration" or pilot.revealed_at is not None


def record_expert(session: Session, case: PilotCase, *, recommendation: str, note: str, by: str,
                  blind: bool) -> None:
    if recommendation not in RECOMMENDATIONS:
        raise PilotError(f"the call must be one of {', '.join(RECOMMENDATIONS)}")
    if case.expert_recommendation:
        raise PilotError("this case already has an expert call; it is not overwritten")
    case.expert_recommendation, case.expert_note = recommendation, (note or "").strip() or None
    case.expert_by, case.expert_blind, case.expert_at = by, bool(blind), datetime.now(timezone.utc)
    session.commit()


# -- 6. report -----------------------------------------------------------------------
def _calls(rows: list[dict], key: str, cfg: dict) -> dict:
    pos = [r for r in rows if r[key] in cfg["positive_recommendations"]]
    neg = [r for r in rows if r[key] in cfg["negative_recommendations"]]
    kw = dict(confidence=cfg.get("confidence", 0.95), min_sample=cfg.get("min_sample", 5))
    return {"positive_ended_well": wilson(sum(r["class"] == "good" for r in pos), len(pos), **kw),
            "negative_ended_badly": wilson(sum(r["class"] == "bad" for r in neg), len(neg), **kw)}


def group_report(pilot: Pilot, group: str, cfg: dict, ucfg: dict) -> dict:
    """Numbers for one group; outcomes of a hidden group are never read."""
    cases = group_cases(pilot, group)
    if not outcomes_visible(pilot, group):
        return {"group": group, "hidden": True, "cases": len(cases),
                "ran": sum(1 for c in cases if c.run_id)}
    cfg = dict(cfg, confidence=ucfg["confidence"], min_sample=ucfg["min_sample"])
    rows = []
    for c in cases:
        r = c.run.result if c.run else None
        probe = (c.run.manifest.get("contamination_probe") or {}) if c.run else {}
        rows.append({
            "reference": c.reference, "title": c.asset.title, "asset_id": str(c.asset_id),
            "as_of": c.as_of.isoformat(), "outcome": c.outcome, "outcome_date": c.outcome_date.isoformat(),
            "class": outcome_class(c.outcome, cfg), "run_id": str(c.run_id) if c.run_id else None,
            "error": c.run_error, "recommendation": r["recommendation"] if r else None,
            "score": r["score"] if r else None, "coverage": r["coverage"] if r else None,
            "contaminated": bool(probe.get("after_cut_off")),
            "probe": probe.get("verdict") if probe.get("status") == "done" else None,
            "expert": c.expert_recommendation, "expert_blind": c.expert_blind,
            "expert_after_reveal": bool(c.expert_at and pilot.revealed_at and c.expert_at > pilot.revealed_at),
        })
    scored = [r for r in rows if r["score"] is not None]
    kw = dict(confidence=ucfg["confidence"], samples=ucfg["bootstrap_samples"], seed=ucfg["seed"],
              min_sample=ucfg["min_sample"])

    def auc_of(rs):
        return auc_interval([r["score"] for r in rs if r["class"] == "good"],
                            [r["score"] for r in rs if r["class"] == "bad"], **kw)

    ran = [r for r in rows if r["recommendation"]]
    clean = [r for r in scored if not r["contaminated"]]
    experts = [r for r in rows if r["expert"] and r["expert_blind"] and not r["expert_after_reveal"]]
    both = [r for r in experts if r["recommendation"]]
    return {
        "group": group, "hidden": False, "cases": len(rows), "rows": rows,
        "ran": len(ran), "failed": sum(1 for r in rows if r["error"]),
        "unscored": sum(1 for r in ran if r["score"] is None),
        "auc": auc_of(scored), "auc_without_contaminated": auc_of(clean),
        "contaminated": sum(1 for r in rows if r["contaminated"]),
        "engine": _calls(ran, "recommendation", cfg),
        "expert": _calls(experts, "expert", cfg) if experts else None,
        "expert_cases": len(experts),
        "expert_excluded": sum(1 for r in rows if r["expert"]) - len(experts),
        "agreement": wilson(sum(r["expert"] == r["recommendation"] for r in both), len(both),
                            ucfg["confidence"], ucfg["min_sample"]),
        "recommendations": {k: sum(1 for r in ran if r["recommendation"] == k) for k in RECOMMENDATIONS},
    }


def protocol_status(pilot: Pilot, config_dir: str = "config") -> dict:
    reg = pilot.registration
    drift = config_drift(pilot, config_dir) if pilot.frozen_hashes else None
    changed_since_registration = sorted(
        n for n in set(reg["config_sha256"]) | set(pilot.frozen_hashes or {})
        if (pilot.frozen_hashes or reg["config_sha256"]).get(n) != reg["config_sha256"].get(n))
    return {"registered_at": reg["registered_at"], "seed": pilot.seed, "counts": reg["counts"],
            "frozen": pilot.frozen_hashes is not None, "frozen_at": pilot.frozen_at, "frozen_by": pilot.frozen_by,
            "tuned_during_calibration": changed_since_registration if pilot.frozen_hashes else None,
            "drift_since_freeze": drift, "test_started": test_started(pilot),
            "test_complete": test_complete(pilot), "revealed_at": pilot.revealed_at}


def pilots(session: Session) -> list[Pilot]:
    return list(session.execute(select(Pilot).order_by(Pilot.created_at.desc())).scalars())


def to_markdown(pilot: Pilot, reports: list[dict], status: dict) -> str:
    out = [f"# FORGE retrospective pilot — {pilot.name}", "",
           f"Registered {status['registered_at'][:10]} · seed {status['seed']} · "
           f"calibration {status['counts']['calibration']} · test {status['counts']['test']} (good/bad)", ""]
    if status["frozen"]:
        tuned = status["tuned_during_calibration"]
        out.append(f"Configuration frozen {status['frozen_at']:%Y-%m-%d} by {status['frozen_by']}"
                   + (f"; tuned during calibration: {', '.join(tuned)}" if tuned else "; unchanged since registration"))
        if status["drift_since_freeze"]:
            out.append(f"**Changed since the freeze: {', '.join(status['drift_since_freeze'])}**")
    else:
        out.append("Configuration not frozen yet.")
    for rep in reports:
        out += ["", f"## {rep['group'].capitalize()} group"]
        if rep["hidden"]:
            out.append(f"Outcomes hidden until every test case has run ({rep['ran']}/{rep['cases']}).")
            continue
        out += [f"- Cases {rep['cases']}, run {rep['ran']}, failed {rep['failed']}, too little known to score "
                f"{rep['unscored']}",
                f"- AUC (good above bad): {rep['auc'].text()}",
                f"- AUC without the {rep['contaminated']} case(s) the model may already know: "
                f"{rep['auc_without_contaminated'].text()}",
                f"- Engine 'Advance' ended well: {rep['engine']['positive_ended_well'].text()}",
                f"- Engine 'Park / Release' ended badly: {rep['engine']['negative_ended_badly'].text()}"]
        if rep["expert"]:
            out += [f"- Expert 'Advance' ended well: {rep['expert']['positive_ended_well'].text()}",
                    f"- Expert 'Park / Release' ended badly: {rep['expert']['negative_ended_badly'].text()}",
                    f"- Engine and expert agree: {rep['agreement'].text()}"]
        out += ["", "| Case | As of | Engine | Score | Expert | Outcome | Model may know |",
                "|---|---|---|---|---|---|---|"]
        for r in rep["rows"]:
            score = "—" if r["score"] is None else f"{r['score']:.2f}"
            out.append(f"| {r['reference']} | {r['as_of']} | {r['recommendation'] or r['error'] or 'not run'} | "
                       f"{score} | {r['expert'] or '—'} | {r['outcome']} ({r['outcome_date']}) | "
                       f"{'yes' if r['contaminated'] else ''} |")
    out += ["", "Report only. Calibrate on one group, judge on the other; a small pilot gives wide intervals."]
    return "\n".join(out) + "\n"
