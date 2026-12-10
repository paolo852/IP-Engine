"""Validating the dormancy-diagnosis rules against realised outcomes.

A synthetic portfolio is built so each verdict appears once: a rule that
separates bad from good outcomes (predictive), one that does not (not
predictive), one that points the wrong way (inverse), and one with too little
data. Leakage guards: only snapshots taken BEFORE the outcome count; unknown
findings and non-terminal outcomes are ignored.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from forge.config import ConfigError, load_diagnosis_config, load_recalibration_config
from forge.db.models import DiagnosisSnapshot, DiagnosisValidationLog, OutcomeType
from forge.diagnosis_validation import save_snapshot, validate_diagnoses
from forge.output.decisions import capture_outcome
from forge.repository import save_asset

from .synthetic.assets import synthetic_patent_bundle

RECAL = load_recalibration_config("config/recalibration.yaml")
DCFG = load_diagnosis_config("config/diagnosis.yaml")
EARLIER = datetime.now(timezone.utc) - timedelta(days=30)


def _asset_with(session, findings: dict, outcome: OutcomeType, *, taken_at=EARLIER):
    asset = save_asset(session, synthetic_patent_bundle())
    if findings is not None:
        save_snapshot(session, asset.id, findings, trigger="decision", taken_at=taken_at)
    capture_outcome(session, asset, outcome=outcome, recorded_by="ops")
    return asset


def _portfolio(session):
    for i in range(4):  # four assets that ended badly
        _asset_with(session, {
            "residual_life": "indicated",
            "fragmented_ownership": "indicated" if i < 2 else "clear",
            "encumbrance": "clear",
            "capital_intensity": "indicated" if i == 0 else "unknown",
        }, OutcomeType.abandoned)
    for i in range(4):  # four that ended well
        _asset_with(session, {
            "residual_life": "clear",
            "fragmented_ownership": "indicated" if i < 2 else "clear",
            "encumbrance": "indicated",
            "capital_intensity": "unknown",
        }, OutcomeType.licensed)


def _rules(result):
    return {r.barrier: r for r in result.rules}


def test_each_verdict_from_a_synthetic_portfolio(session):
    _portfolio(session)
    result = validate_diagnoses(session, recal_cfg=RECAL, diagnosis_cfg=DCFG)
    rules = _rules(result)
    assert result.evaluable == 8

    rl = rules["residual_life"]  # 4/4 bad when indicated, 0/4 when clear
    assert (rl.indicated_bad, rl.indicated_good, rl.clear_bad, rl.clear_good) == (4, 0, 0, 4)
    assert rl.lift == pytest.approx(1.0) and rl.verdict == "predictive"

    fo = rules["fragmented_ownership"]  # 50% bad either way
    assert fo.lift == pytest.approx(0.0) and fo.verdict == "not_predictive"

    en = rules["encumbrance"]  # flagged assets did better
    assert en.lift == pytest.approx(-1.0) and en.verdict == "inverse"

    ci = rules["capital_intensity"]  # one indicated, the rest unknown (excluded)
    assert ci.n_indicated == 1 and ci.n_clear == 0
    assert ci.verdict == "insufficient_data"


def test_only_snapshots_taken_before_the_outcome_count(session):
    later = datetime.now(timezone.utc) + timedelta(days=1)
    _asset_with(session, {"residual_life": "indicated"}, OutcomeType.abandoned, taken_at=later)
    _asset_with(session, None, OutcomeType.licensed)  # outcome, no snapshot at all
    result = validate_diagnoses(session, recal_cfg=RECAL, diagnosis_cfg=DCFG, persist=False)
    assert result.evaluable == 0 and result.not_evaluable == 2
    assert _rules(result)["residual_life"].n_indicated == 0


def test_non_terminal_outcomes_are_ignored(session):
    _asset_with(session, {"residual_life": "indicated"}, OutcomeType.in_progress)
    result = validate_diagnoses(session, recal_cfg=RECAL, diagnosis_cfg=DCFG, persist=False)
    assert result.evaluable == 0 and result.not_evaluable == 0


def test_run_is_logged_with_the_thresholds_in_force(session):
    _portfolio(session)
    result = validate_diagnoses(session, recal_cfg=RECAL, diagnosis_cfg=DCFG)
    log = session.get(DiagnosisValidationLog, result.id)
    assert log.evaluable == 8
    assert log.config_snapshot["min_lift"] == RECAL.diagnosis_min_lift
    assert log.config_snapshot["min_residual_life_years"] == DCFG.min_residual_life_years
    verdicts = {r["barrier"]: r["verdict"] for r in log.results}
    assert verdicts["residual_life"] == "predictive"


def test_preview_does_not_log(session):
    _portfolio(session)
    validate_diagnoses(session, recal_cfg=RECAL, diagnosis_cfg=DCFG, persist=False)
    assert session.query(DiagnosisValidationLog).count() == 0


def test_caveat_is_always_reported(session):
    result = validate_diagnoses(session, recal_cfg=RECAL, diagnosis_cfg=DCFG, persist=False)
    assert "not independent" in result.caveat


def test_config_validates_thresholds(tmp_path):
    base = (
        "outcome_quality: {spun_out: 1.0, abandoned: 0.0}\n"
        "good_outcomes: [spun_out]\nbad_outcomes: [abandoned]\n"
        "min_sample: 4\nmin_separation: 0.1\n"
    )
    p = tmp_path / "r.yaml"
    p.write_text(base)  # section omitted -> defaults
    assert load_recalibration_config(p).diagnosis_min_per_group == 3
    p.write_text(base + "diagnosis_validation: {min_lift: 0}\n")
    with pytest.raises(ConfigError, match="min_lift"):
        load_recalibration_config(p)


# -- snapshots are taken where decisions happen -----------------------------
def test_cli_decision_freezes_the_diagnosis(session):
    from forge.cli import main

    asset = save_asset(session, synthetic_patent_bundle())
    assert main(["decide", str(asset.id), "park", "--by", "committee"]) == 0
    snaps = session.query(DiagnosisSnapshot).filter_by(asset_id=asset.id).all()
    assert len(snaps) == 1 and snaps[0].trigger == "decision"
    assert snaps[0].findings["fragmented_ownership"] == "indicated"


def test_cli_manual_snapshot_and_validation_report(session, capsys):
    from forge.cli import main

    save_asset(session, synthetic_patent_bundle())
    assert main(["diagnose", "--snapshot"]) == 0
    assert "froze the current diagnosis of 1 asset" in capsys.readouterr().out
    assert session.query(DiagnosisSnapshot).filter_by(trigger="manual").count() == 1

    assert main(["validate-diagnosis"]) == 0
    out = capsys.readouterr().out
    assert "diagnosis validation on" in out and "not independent" in out
    assert session.query(DiagnosisValidationLog).count() == 1
