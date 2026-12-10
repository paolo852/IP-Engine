"""Renewal decisions: deadlines, the evidence brief + suggestion, the decision record."""

from __future__ import annotations

from datetime import date

import pytest

from forge.config import load_diagnosis_config, load_dormancy_config, load_trl_config
from forge.db.models import Asset, AssetType
from forge.renewal import (
    RenewalConfig,
    decide_renewal,
    load_renewal_config,
    next_due,
    renewal_brief,
    renewals_due,
)
from forge.repository import save_asset
from forge.workflow import GateError, get_stage, park

from .synthetic.assets import synthetic_patent_bundle

CFG = load_renewal_config()
TRL = load_trl_config("config/trl.yaml")
DIAG = dict(cfg=load_diagnosis_config("config/diagnosis.yaml"), trl_cfg=TRL,
            dormancy_cfg=load_dormancy_config("config/dormancy.yaml"))
TODAY = date(2026, 12, 10)  # synthetic patent filed 2019-03-01 -> next deadline 2027-03-01


def _brief(session, asset, today=TODAY):
    return renewal_brief(session, asset, today=today, cfg=CFG, trl_cfg=TRL, diagnosis_cfgs=DIAG)


def test_next_due_is_the_next_filing_anniversary():
    a = Asset(asset_type=AssetType.patent, source_layer="x", key_dates={"filing_date": "2019-03-01"})
    assert next_due(a, today=TODAY, cfg=CFG) == date(2027, 3, 1)
    assert next_due(a, today=date(2027, 3, 1), cfg=CFG) == date(2027, 3, 1)  # due today


def test_no_deadline_for_lapsed_expired_or_non_patents():
    lapsed = Asset(asset_type=AssetType.patent, source_layer="x", fee_status="lapsed",
                   key_dates={"filing_date": "2019-03-01"})
    old = Asset(asset_type=AssetType.patent, source_layer="x", key_dates={"filing_date": "2004-01-01"})
    thesis = Asset(asset_type=AssetType.thesis, source_layer="x", key_dates={"filing_date": "2019-03-01"})
    assert next_due(lapsed, today=TODAY, cfg=CFG) is None
    assert next_due(old, today=TODAY, cfg=CFG) is None  # past the 20-year term
    assert next_due(thesis, today=TODAY, cfg=CFG) is None


def test_renewals_due_lists_undecided_deadlines_in_the_window(session):
    asset = save_asset(session, synthetic_patent_bundle())
    assert [(a.id, d) for a, d in renewals_due(session, today=TODAY, cfg=CFG)] == [(asset.id, date(2027, 3, 1))]
    narrow = RenewalConfig(first_renewal_year=3, max_term_years=20, window_days=30)
    assert renewals_due(session, today=TODAY, cfg=narrow) == []


def test_unscreened_asset_gets_no_suggestion_but_a_reason(session):
    asset = save_asset(session, synthetic_patent_bundle())
    brief = _brief(session, asset)
    assert brief.due_on == date(2027, 3, 1) and brief.suggestion is None
    assert "screen it before the deadline" in brief.reasons[0]
    assert brief.evidence["stage"] == "screen"


def test_parked_with_long_residual_life_suggests_a_narrowed_renewal(session):
    asset = save_asset(session, synthetic_patent_bundle())
    park(session, asset, kind="park", reason="no adopter", condition="a producer appears",
         created_by="t2m", today=TODAY)
    brief = _brief(session, asset)
    assert brief.suggestion == "renew_narrowed"


def test_decision_records_the_evidence_and_release_needs_approval(session):
    asset = save_asset(session, synthetic_patent_bundle())
    brief = _brief(session, asset)
    with pytest.raises(GateError, match="rationale"):
        decide_renewal(session, asset, due_on=brief.due_on, decision="let_lapse", decided_by="tto", brief=brief)
    with pytest.raises(GateError, match="approval"):
        decide_renewal(session, asset, due_on=brief.due_on, decision="release", decided_by="tto",
                       brief=brief, rationale="no route")
    row = decide_renewal(session, asset, due_on=brief.due_on, decision="release", decided_by="tto",
                         brief=brief, rationale="no route after two waves", approved_by="Rector")
    assert row.evidence["stage"] == "screen" and row.engine_suggestion is None
    assert get_stage(session, asset.id) == "released"
    assert renewals_due(session, today=TODAY, cfg=CFG) == []  # decided -> no longer due
    with pytest.raises(GateError, match="already recorded"):
        decide_renewal(session, asset, due_on=brief.due_on, decision="renew", decided_by="tto", brief=brief)


def test_renewal_permission_is_tto_only():
    from forge.config import load_governance_config
    from forge.governance import permissions_for

    gov = load_governance_config("config/governance.yaml")
    assert "renew" in permissions_for("tto", gov)
    assert "renew" not in permissions_for("analyst", gov)
    assert "renew" not in permissions_for("committee", gov)
