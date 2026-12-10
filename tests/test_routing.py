"""Step 4 routing matrix (Excellence §1.2.4): readiness × vehicle, after the fit gate."""

from __future__ import annotations

from datetime import date

import pytest

from forge.config import load_trl_config
from forge.db.models import AssetRouting, NeedOutcome
from forge.fit import record_fit
from forge.graph import resolve_company
from forge.repository import save_asset
from forge.routing import MATRIX, compute_routing, get_routing, route_asset
from forge.validation import record_trl_check

from .synthetic.assets import synthetic_patent_bundle

TRL = load_trl_config("config/trl.yaml")

COMPLETE = dict(
    interview_date=date(2026, 11, 20),
    interviewee_role="Head of operations",
    problem="rack power is the binding constraint",
    current_alternative="electrical links",
    consequence="clusters capped below planned density",
    performance_required="<1 pJ/bit at 400G",
    decision_maker="CTO",
    why_asset_fits="micro-ring modulators cut link energy",
    technical_gaps="none",
    company_confirmed=True,
)


@pytest.mark.parametrize("cell,path", [
    (("existing", "ready"), "licensing_sprint"),
    (("existing", "development"), "codevelopment_sprint"),
    (("new", "ready"), "venture_sprint"),
    (("new", "development"), "maturation_sprint"),
])
def test_the_four_cells(cell, path):
    assert MATRIX[cell] == path


def _asset(session):
    asset = save_asset(session, synthetic_patent_bundle())
    company, _ = resolve_company(session, name="Aurora Photonics GmbH")
    session.commit()
    return asset, company


def _fit(session, asset, company, role, **over):
    kw = dict(COMPLETE, **over)
    outcome = kw.pop("outcome", NeedOutcome.need_confirmed)
    return record_fit(session, asset, company_id=company.id, adopter_role=role,
                      outcome=outcome, validated_by="fellow", **kw)


def test_pending_until_an_interview_is_recorded(session):
    asset, _ = _asset(session)
    r = compute_routing(session, asset.id, trl_cfg=TRL)
    assert r.status == "pending" and r.suggested_path is None
    assert "fit gate" in r.rationale


def test_pending_when_the_fit_record_is_incomplete(session):
    asset, company = _asset(session)
    _fit(session, asset, company, "customer", problem=None, company_confirmed=False)
    r = compute_routing(session, asset.id, trl_cfg=TRL)
    assert r.status == "pending"
    assert any("problem they need to solve" in x for x in r.reasons)
    assert any("not yet confirmed by the company" in x for x in r.reasons)


def test_no_confirmed_need_suggests_park(session):
    asset, company = _asset(session)
    _fit(session, asset, company, "customer", outcome=NeedOutcome.need_denied)
    r = compute_routing(session, asset.id, trl_cfg=TRL)
    assert r.suggested_path == "park"


def test_producer_confirmed_and_ready_suggests_licensing(session):
    asset, company = _asset(session)
    _fit(session, asset, company, "producer")
    record_trl_check(session, asset, trl_band="6-9", recorded_by="inv")
    r = compute_routing(session, asset.id, trl_cfg=TRL)
    assert (r.vehicle, r.readiness, r.suggested_path) == ("existing", "ready", "licensing_sprint")


def test_customer_only_suggests_a_new_company(session):
    asset, company = _asset(session)
    _fit(session, asset, company, "customer")
    record_trl_check(session, asset, trl_band="6-9", recorded_by="inv")
    r = compute_routing(session, asset.id, trl_cfg=TRL)
    assert (r.vehicle, r.suggested_path) == ("new", "venture_sprint")


def test_a_customer_able_to_license_is_an_existing_vehicle(session):
    asset, company = _asset(session)
    _fit(session, asset, company, "customer", can_license=True)
    record_trl_check(session, asset, trl_band="2-4", recorded_by="inv")
    r = compute_routing(session, asset.id, trl_cfg=TRL)
    assert (r.vehicle, r.readiness, r.suggested_path) == ("existing", "development", "codevelopment_sprint")


def test_adopter_reported_gaps_mean_further_development_even_at_high_trl(session):
    # "without a universal TRL threshold": the application's requirements win.
    asset, company = _asset(session)
    _fit(session, asset, company, "customer", technical_gaps="needs 10x lower insertion loss")
    record_trl_check(session, asset, trl_band="6-9", recorded_by="inv")
    r = compute_routing(session, asset.id, trl_cfg=TRL)
    assert (r.readiness, r.suggested_path) == ("development", "maturation_sprint")
    assert any("insertion loss" in x for x in r.reasons)


def test_readiness_stays_open_without_the_inventor_band(session):
    asset, company = _asset(session)
    _fit(session, asset, company, "producer")
    r = compute_routing(session, asset.id, trl_cfg=TRL)
    assert r.status == "pending" and r.vehicle == "existing" and r.readiness is None
    assert "never estimates TRL" in r.rationale


def test_route_asset_recomputes_in_place(session):
    asset, company = _asset(session)
    route_asset(session, asset, trl_cfg=TRL)
    assert get_routing(session, asset.id).status == "pending"
    _fit(session, asset, company, "producer")
    record_trl_check(session, asset, trl_band="6-9", recorded_by="inv")
    route_asset(session, asset, trl_cfg=TRL)
    assert get_routing(session, asset.id).suggested_path == "licensing_sprint"
    assert session.query(AssetRouting).filter_by(asset_id=asset.id).count() == 1
