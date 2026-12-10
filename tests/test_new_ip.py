"""New IP light track (Excellence §1.2.5): day-zero brief -> shared fit gate and committee."""

from __future__ import annotations

from datetime import date

import pytest

from forge.config import load_governance_config
from forge.db.models import AssetStage, NeedOutcome, StageEvent
from forge.fit import record_fit
from forge.governance import DataProtectionError
from forge.repository import save_asset
from forge.workflow import (
    GateError,
    advance,
    gate_brief,
    get_stage,
    next_action,
    record_filing,
    set_owner,
    start_new_ip,
)

from .synthetic.assets import synthetic_patent_bundle
from .test_routing import COMPLETE
from .test_workflow import _with_adopters

TODAY = date(2026, 12, 10)


def test_new_ip_starts_at_the_brief_not_at_screening(session):
    asset = save_asset(session, synthetic_patent_bundle())
    start_new_ip(session, asset, trigger="doctoral", actor="t2m", deadline=date(2027, 6, 30))
    row = session.query(AssetStage).filter_by(asset_id=asset.id).one()
    assert (row.stage, row.track, row.trigger) == ("brief", "new_ip", "doctoral")
    act = next_action(session, asset.id, today=TODAY)
    assert "before the candidate leaves" in act.what and act.due == date(2027, 6, 30)


def test_an_asset_already_in_the_flow_cannot_switch_track(session):
    asset = save_asset(session, synthetic_patent_bundle())
    start_new_ip(session, asset, trigger="project_end", actor="t2m")
    with pytest.raises(GateError, match="not entered the flow"):
        start_new_ip(session, asset, trigger="doctoral", actor="t2m")


def test_disclosure_brief_needs_adopters_and_the_filing_decision(session):
    asset = save_asset(session, synthetic_patent_bundle())  # stands in for a disclosure (see governance test)
    start_new_ip(session, asset, trigger="disclosure", actor="t2m")
    gate = gate_brief(session, asset.id)
    assert not gate.ok and any("filing decision" in r for r in gate.reasons)
    assert any("no named adopters" in r for r in gate.reasons)
    assert next_action(session, asset.id).who == "TTO"

    _with_adopters(session, asset)
    record_filing(session, asset, decision="file_narrow", territories="EP, US", decided_by="tto",
                  early_adopters="Aurora Photonics GmbH", rationale="one confirmed application area")
    assert advance(session, asset, actor="t2m") == "validate"   # the brief replaced steps 1-2


def test_project_end_needs_an_owner_and_a_next_step(session):
    asset = save_asset(session, synthetic_patent_bundle())
    start_new_ip(session, asset, trigger="project_end", actor="t2m", deadline=date(2027, 2, 28))
    _with_adopters(session, asset)
    with pytest.raises(GateError, match="owner and a next step"):
        advance(session, asset, actor="t2m")
    set_owner(session, asset, owner="Dr. G. Marino", next_step="exploitation check with the two industrial partners")
    assert advance(session, asset, actor="t2m") == "validate"


def test_new_ip_then_shares_the_fit_gate_and_the_committee(session):
    asset = save_asset(session, synthetic_patent_bundle())
    start_new_ip(session, asset, trigger="doctoral", actor="t2m", owner="Venture Resident")
    company = _with_adopters(session, asset)
    advance(session, asset, actor="t2m")
    with pytest.raises(GateError):  # same fit gate as the dormant stock
        advance(session, asset, actor="t2m")
    record_fit(session, asset, company_id=company.id, adopter_role="producer",
               outcome=NeedOutcome.need_confirmed, validated_by="fellow", **COMPLETE)
    assert advance(session, asset, actor="t2m") == "decide"
    moves = [(e.from_stage, e.to_stage) for e in session.query(StageEvent).order_by(StageEvent.at)]
    assert moves == [(None, "brief"), ("brief", "validate"), ("validate", "decide")]


def test_disclosures_stay_blocked_in_development_and_allowed_in_production():
    from forge.governance import assert_storable

    gov = load_governance_config("config/governance.yaml")
    with pytest.raises(DataProtectionError):
        assert_storable("disclosure", "synthetic", gov)  # rule 6 holds for new IP too
    from dataclasses import replace

    assert assert_storable("disclosure", "internal", replace(gov, mode="production_eu")) is None
