"""Dormancy diagnosis — WHY an asset is sleeping (the "doctor").

Every barrier is checked in its three states (indicated / clear / unknown), plus
the invariants: an indicated finding always carries evidence pointers and a
therapy; an unknown finding carries the question that resolves it and never
invented evidence; TRL is only ever read from the inventor (rule 5).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pytest

from forge.config import (
    ConfigError,
    load_diagnosis_config,
    load_dormancy_config,
    load_trl_config,
)
from forge.db.models import Asset, AssetType
from forge.diagnosis import DiagnosisInputs, Finding, diagnose

CFG = load_diagnosis_config("config/diagnosis.yaml")
TRL = load_trl_config("config/trl.yaml")
DORM = load_dormancy_config("config/dormancy.yaml")
AS_OF = date(2026, 12, 10)


@dataclass
class _Ev:  # minimal stand-in for an Evidence row
    stream: str
    snippet: str


def _asset(**over) -> Asset:
    base = dict(
        asset_type=AssetType.patent,
        source_layer="L1.synthetic",
        title="Synthetic sensor",
        owners=["Synthetic Research Org"],
        co_owners=None,
        key_dates={"filing_date": "2019-03-01"},
        encumbrances="none recorded",
        classification_codes=["G02B 6/12"],
    )
    base.update(over)
    return Asset(**base)


def _run(asset=None, **inp) -> dict:
    d = diagnose(DiagnosisInputs(asset=asset or _asset(), **inp),
                 cfg=CFG, trl_cfg=TRL, dormancy_cfg=DORM, as_of=AS_OF)
    return {f.barrier: f for f in d.findings}


# -- each barrier ------------------------------------------------------------
def test_residual_life_short_is_indicated_with_evidence():
    f = _run(_asset(key_dates={"filing_date": "2008-01-01"}))["residual_life"]
    assert f.status is Finding.indicated
    assert f.evidence == ["asset.key_dates.filing_date=2008-01-01"]
    assert "recover" in f.detail


def test_residual_life_long_is_clear_and_unknown_without_dates():
    assert _run()["residual_life"].status is Finding.clear  # filed 2019 -> ~12y left
    f = _run(_asset(key_dates=None))["residual_life"]
    assert f.status is Finding.unknown and f.question


def test_residual_life_not_applicable_to_project_results():
    assert "residual_life" not in _run(_asset(asset_type=AssetType.project_result))


def test_low_maturity_is_read_only_from_the_inventor():
    unknown = _run()["low_maturity"]
    assert unknown.status is Finding.unknown
    assert "never estimates TRL" in unknown.detail and "trl-form" in unknown.question
    assert _run(trl_band="2-4")["low_maturity"].status is Finding.indicated
    assert _run(trl_band="6-9")["low_maturity"].status is Finding.clear


def test_weak_market_pull_uses_the_scored_dimension():
    assert _run()["weak_market_pull"].status is Finding.unknown
    weak = [{"dimension": "market_pull", "value": 0.1, "rationale": "pull=0"}]
    strong = [{"dimension": "market_pull", "value": 0.8, "rationale": "pull=4"}]
    indeterminate = [{"dimension": "market_pull", "value": None, "rationale": "n/a"}]
    assert _run(score_dimensions=weak)["weak_market_pull"].status is Finding.indicated
    assert _run(score_dimensions=strong)["weak_market_pull"].status is Finding.clear
    assert _run(score_dimensions=indeterminate)["weak_market_pull"].status is Finding.unknown


def test_validated_demand_follows_company_responses():
    assert _run()["no_validated_demand"].status is Finding.unknown
    f = _run(need_outcomes=["need_denied", "no_response"])["no_validated_demand"]
    assert f.status is Finding.indicated and "none confirmed" in f.detail
    assert _run(need_outcomes=["need_denied", "need_confirmed"])["no_validated_demand"].status is Finding.clear


def test_regulatory_barrier_from_named_regulations():
    reg = [_Ev("S3_roadmaps", "regulation: EU Machinery Regulation (EUR-Lex)")]
    roadmap = [_Ev("S3_roadmaps", "roadmap: Photonics Roadmap (Photonics21)")]
    assert _run(evidence=reg)["regulatory_barrier"].status is Finding.indicated
    assert _run(evidence=roadmap)["regulatory_barrier"].status is Finding.clear
    assert _run()["regulatory_barrier"].status is Finding.unknown  # no S3 evidence at all


def test_capital_intensity_from_ipc_classes():
    assert _run(_asset(classification_codes=["H01L   21/00"]))["capital_intensity"].status is Finding.indicated
    assert _run()["capital_intensity"].status is Finding.clear  # G02B
    assert _run(_asset(classification_codes=None))["capital_intensity"].status is Finding.unknown


def test_fragmented_ownership_and_encumbrance():
    two = _run(_asset(co_owners=["Synthetic University"]))
    assert two["fragmented_ownership"].status is Finding.indicated
    assert _run()["fragmented_ownership"].status is Finding.clear
    assert _run(_asset(encumbrances="exclusive option to Acme"))["encumbrance"].status is Finding.indicated
    assert _run()["encumbrance"].status is Finding.clear
    assert _run(_asset(encumbrances=None))["encumbrance"].status is Finding.unknown


def test_team_engagement_needs_an_inventor_response():
    assert _run()["team_engagement"].status is Finding.unknown
    assert _run(trl_band="6-9")["team_engagement"].status is Finding.clear


# -- invariants (rules 1, 4) ---------------------------------------------------
def test_indicated_carry_evidence_and_therapy_unknown_carry_questions():
    findings = _run(
        _asset(key_dates={"filing_date": "2008-01-01"}, co_owners=["U"],
               classification_codes=["H01M 10/05"], encumbrances=None),
        need_outcomes=["need_denied"],
    ).values()
    for f in findings:
        if f.status is Finding.indicated:
            assert f.evidence and f.remedy and not f.question
        if f.status is Finding.unknown:
            assert f.question and not f.evidence and not f.remedy


def test_summary_and_primary_follow_config_order():
    d = diagnose(
        DiagnosisInputs(asset=_asset(key_dates={"filing_date": "2008-01-01"}, co_owners=["U"])),
        cfg=CFG, trl_cfg=TRL, dormancy_cfg=DORM, as_of=AS_OF,
    )
    assert d.primary.barrier == "residual_life"  # first indicated in config order
    s = d.summary()
    assert "residual patent life too short" in s and "fragmented ownership" in s
    assert "hypothesis" in s and "unknown" in s


def test_config_rejects_an_unknown_barrier(tmp_path):
    p = tmp_path / "d.yaml"
    p.write_text("barriers:\n  vibes:\n    label: x\n    remedy: y\n")
    with pytest.raises(ConfigError, match="unknown diagnosis barrier"):
        load_diagnosis_config(p)


# -- against the store ---------------------------------------------------------
def _seed(session):
    from forge.db.models import NeedOutcome, Track
    from forge.graph import resolve_company
    from forge.repository import save_asset
    from forge.validation import record_need_validation, record_trl_check

    from .synthetic.assets import synthetic_patent_bundle

    asset = save_asset(session, synthetic_patent_bundle())
    company, _ = resolve_company(session, name="Aurora Photonics GmbH")
    session.commit()
    record_trl_check(session, asset, trl_band="2-4", recorded_by="inv")
    record_need_validation(session, asset, company_id=company.id, track=Track.customer,
                           outcome=NeedOutcome.need_confirmed, validated_by="a")
    # A later denial by the same company overrides (latest wins, as in routing).
    record_need_validation(session, asset, company_id=company.id, track=Track.customer,
                           outcome=NeedOutcome.need_denied, validated_by="a")
    return asset


def test_diagnose_asset_reads_the_stored_signals(session):
    from forge.diagnosis import diagnose_asset

    asset = _seed(session)
    by = {f.barrier: f for f in diagnose_asset(
        session, asset, cfg=CFG, trl_cfg=TRL, dormancy_cfg=DORM, as_of=AS_OF).findings}
    assert by["low_maturity"].status is Finding.indicated          # inventor said 2-4
    assert by["no_validated_demand"].status is Finding.indicated   # latest = denied
    assert by["fragmented_ownership"].status is Finding.indicated  # org + university
    assert by["team_engagement"].status is Finding.clear           # inventor answered


def test_portfolio_tallies_rank_the_dominant_barriers(session):
    from forge.diagnosis import portfolio_diagnosis
    from forge.repository import save_asset

    from .synthetic.assets import synthetic_patent_bundle

    _seed(session)
    save_asset(session, synthetic_patent_bundle())
    pf = portfolio_diagnosis(session, cfg=CFG, trl_cfg=TRL, dormancy_cfg=DORM, as_of=AS_OF)
    assert pf.asset_count == 2
    top = pf.tallies[0]
    assert top.barrier == "fragmented_ownership" and top.indicated == 2  # both co-owned
    counts = [t.indicated for t in pf.tallies]
    assert counts == sorted(counts, reverse=True)
