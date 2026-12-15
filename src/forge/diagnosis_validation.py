"""Validate the dormancy-diagnosis RULES against realised outcomes.

The diagnosis (diagnosis.py) is a set of deterministic rules with heuristic
thresholds. This module asks, for each rule, the one question that makes the
method "reliable and repeatable" (kick-off, M. Granieri): when the rule said a
barrier was PRESENT, did the asset actually end badly more often than when it
said the barrier was ABSENT?

Method (transparent, no learning):

1. Freeze the diagnosis when it informs a decision (``snapshot_diagnosis``). The
   validation reads ONLY snapshots taken at or before the outcome was recorded —
   recomputing today would leak later information and flatter the rules.
2. For every asset with a terminal outcome (good: spun_out/licensed; bad:
   parked/abandoned — from recalibration.yaml), take its latest prior snapshot.
3. Per barrier, a 2x2 table over evaluable assets: indicated vs clear x bad vs
   good. ``unknown`` findings are excluded — they assert nothing.
4. lift = bad-rate(indicated) - bad-rate(clear). Verdict per rule:
   * ``insufficient_data`` — too few assets in either group (min_per_group);
   * ``predictive``        — lift >= min_lift: keep the rule;
   * ``not_predictive``    — |lift| < min_lift: review the rule or its threshold;
   * ``inverse``           — lift <= -min_lift: flagged assets did BETTER; review.

It only PROPOSES; humans decide. Every run is logged with the thresholds in force.

Caveat stated in every report: if the committee acted on the diagnosis (e.g.
parked an asset BECAUSE the diagnosis said its patent life was short), the outcome
is not independent of the rule — a "predictive" verdict partly measures the
committee following the engine. The log keeps the decision trigger for that reason.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import DiagnosisConfig, RecalibrationConfig
from .db.models import Asset, AssetOutcome, DiagnosisSnapshot, DiagnosisValidationLog
from .diagnosis import Diagnosis, diagnose_asset

INDEPENDENCE_CAVEAT = (
    "If the committee acted on the diagnosis itself, outcomes are not independent of "
    "the rules: a 'predictive' verdict then partly measures the committee following "
    "the engine. Treat verdicts as evidence for review, not proof."
)


# -- snapshots ---------------------------------------------------------------
def save_snapshot(
    session: Session,
    asset_id: uuid.UUID,
    findings: dict[str, str],
    *,
    trigger: str,
    taken_at: datetime | None = None,
) -> DiagnosisSnapshot:
    row = DiagnosisSnapshot(asset_id=asset_id, findings=dict(findings), trigger=trigger)
    if taken_at is not None:
        row.taken_at = taken_at
    session.add(row)
    session.commit()
    return row


def findings_of(diagnosis: Diagnosis) -> dict[str, str]:
    return {f.barrier: f.status.value for f in diagnosis.findings}


def snapshot_diagnosis(
    session: Session, asset: Asset, *, trigger: str, causes_cfg: dict | None = None, **cfgs
) -> DiagnosisSnapshot:
    """Compute the diagnosis now and freeze it (e.g. when a decision is recorded).

    The ten causes (T29) are frozen with it as ``cause:<id>`` keys, so their accuracy
    can be measured later against outcomes; the barrier validation ignores those keys."""
    import os

    diagnosis = diagnose_asset(session, asset, **cfgs)
    findings = findings_of(diagnosis)
    if causes_cfg is None:
        path = os.path.join(os.environ.get("FORGE_CONFIG_DIR", "config"), "causes.yaml")
        if os.path.exists(path):
            from .causes import load_causes_config

            causes_cfg = load_causes_config(path)
    if causes_cfg is not None:
        from .causes import causes_for

        findings.update(causes_for(session, asset, diagnosis, causes_cfg).statuses())
        # T30: the Engine's recommendation at that moment, for rank metrics against outcomes (T32)
        ppath = os.path.join(os.environ.get("FORGE_CONFIG_DIR", "config"), "priority.yaml")
        if os.path.exists(ppath):
            from .priority import load_priority_config, priority_for

            p = priority_for(session, asset, diagnosis_cfgs=cfgs, causes_cfg=causes_cfg,
                             cfg=load_priority_config(ppath))
            findings["priority:recommendation"] = p.recommendation
            findings["priority:score"] = "" if p.score is None else f"{p.score:.3f}"
            findings["priority:coverage"] = f"{p.coverage:.3f}"
    return save_snapshot(session, asset.id, findings, trigger=trigger)


# -- validation --------------------------------------------------------------
@dataclass
class RuleValidation:
    barrier: str
    label: str
    indicated_bad: int = 0
    indicated_good: int = 0
    clear_bad: int = 0
    clear_good: int = 0
    bad_rate_indicated: float | None = None
    bad_rate_clear: float | None = None
    lift: float | None = None
    verdict: str = "insufficient_data"
    note: str = ""

    @property
    def n_indicated(self) -> int:
        return self.indicated_bad + self.indicated_good

    @property
    def n_clear(self) -> int:
        return self.clear_bad + self.clear_good


@dataclass
class DiagnosisValidation:
    evaluable: int
    not_evaluable: int  # terminal outcome but no snapshot taken before it
    rules: list[RuleValidation] = field(default_factory=list)
    caveat: str = INDEPENDENCE_CAVEAT
    id: uuid.UUID | None = None

    def summary(self) -> str:
        counts: dict[str, int] = {}
        for r in self.rules:
            counts[r.verdict] = counts.get(r.verdict, 0) + 1
        parts = ", ".join(f"{n} {v}" for v, n in sorted(counts.items()))
        return (
            f"diagnosis validation on {self.evaluable} evaluable asset(s) "
            f"({self.not_evaluable} without a prior snapshot): {parts}"
        )


def _latest_outcomes(session: Session) -> dict:
    out: dict = {}
    stmt = select(AssetOutcome).order_by(AssetOutcome.recorded_at.desc(), AssetOutcome.id.desc())
    for row in session.execute(stmt).scalars():
        out.setdefault(row.asset_id, row)
    return out


def _snapshot_before(session: Session, asset_id: uuid.UUID, when: datetime) -> DiagnosisSnapshot | None:
    stmt = (
        select(DiagnosisSnapshot)
        .where(DiagnosisSnapshot.asset_id == asset_id, DiagnosisSnapshot.taken_at <= when)
        .order_by(DiagnosisSnapshot.taken_at.desc())
        .limit(1)
    )
    return session.execute(stmt).scalars().first()


def _judge(rule: RuleValidation, *, min_per_group: int, min_lift: float) -> None:
    if rule.n_indicated:
        rule.bad_rate_indicated = rule.indicated_bad / rule.n_indicated
    if rule.n_clear:
        rule.bad_rate_clear = rule.clear_bad / rule.n_clear
    if rule.n_indicated < min_per_group or rule.n_clear < min_per_group:
        rule.verdict = "insufficient_data"
        rule.note = (
            f"need >= {min_per_group} assets where indicated and where clear "
            f"(have {rule.n_indicated} / {rule.n_clear})"
        )
        return
    rule.lift = rule.bad_rate_indicated - rule.bad_rate_clear
    if rule.lift >= min_lift:
        rule.verdict = "predictive"
        rule.note = (
            f"indicated assets ended badly {rule.bad_rate_indicated:.0%} vs "
            f"{rule.bad_rate_clear:.0%} when clear — keep the rule"
        )
    elif rule.lift <= -min_lift:
        rule.verdict = "inverse"
        rule.note = (
            f"indicated assets did BETTER ({rule.bad_rate_indicated:.0%} bad vs "
            f"{rule.bad_rate_clear:.0%}) — review the rule"
        )
    else:
        rule.verdict = "not_predictive"
        rule.note = (
            f"no clear difference ({rule.bad_rate_indicated:.0%} vs "
            f"{rule.bad_rate_clear:.0%} bad) — review the rule or its threshold"
        )


def validate_diagnoses(
    session: Session,
    *,
    recal_cfg: RecalibrationConfig,
    diagnosis_cfg: DiagnosisConfig,
    persist: bool = True,
) -> DiagnosisValidation:
    """Test each diagnosis rule against realised outcomes; log the run."""
    good, bad = set(recal_cfg.good_outcomes), set(recal_cfg.bad_outcomes)
    rules = {
        bid: RuleValidation(bid, spec["label"]) for bid, spec in diagnosis_cfg.barriers.items()
    }
    evaluable = not_evaluable = 0

    for asset_id, outcome in _latest_outcomes(session).items():
        value = outcome.outcome.value
        if value not in good and value not in bad:
            continue  # not terminal yet
        snap = _snapshot_before(session, asset_id, outcome.recorded_at)
        if snap is None:
            not_evaluable += 1
            continue
        evaluable += 1
        is_bad = value in bad
        for bid, status in snap.findings.items():
            rule = rules.get(bid)
            if rule is None or status not in ("indicated", "clear"):
                continue  # unknown asserts nothing; retired rules are ignored
            attr = f"{status}_{'bad' if is_bad else 'good'}"
            setattr(rule, attr, getattr(rule, attr) + 1)

    for rule in rules.values():
        _judge(rule, min_per_group=recal_cfg.diagnosis_min_per_group,
               min_lift=recal_cfg.diagnosis_min_lift)

    result = DiagnosisValidation(
        evaluable=evaluable, not_evaluable=not_evaluable, rules=list(rules.values())
    )
    if persist:
        log = DiagnosisValidationLog(
            evaluable=evaluable,
            not_evaluable=not_evaluable,
            results=[{k: v for k, v in asdict(r).items()} for r in result.rules],
            config_snapshot={
                "min_per_group": recal_cfg.diagnosis_min_per_group,
                "min_lift": recal_cfg.diagnosis_min_lift,
                "good_outcomes": sorted(good),
                "bad_outcomes": sorted(bad),
                "min_residual_life_years": diagnosis_cfg.min_residual_life_years,
                "market_pull_floor": diagnosis_cfg.market_pull_floor,
                "capital_intensive_ipc": list(diagnosis_cfg.capital_intensive_ipc),
            },
        )
        session.add(log)
        session.commit()
        result.id = log.id
    return result
