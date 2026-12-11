"""Layer 2 of the graph: "I know this company" (tacit ties)."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from forge.db.models import Asset, Company, NeedHypothesis, Relationship
from forge.graph.tacit import TIP_MODEL, TieError, load_tacit_config, report_tie, tips_for, verify_tie
from forge.matching.repository import save_need_hypotheses
from forge.output.audit import audit_asset


@pytest.fixture(scope="module")
def cfg():
    return load_tacit_config()


def _asset(session):
    from forge.db.models import AssetType

    a = Asset(asset_type=AssetType.patent, source_layer="L1.test")
    session.add(a)
    session.commit()
    return a


def _tip(session, asset, cfg, **kw):
    args = dict(stage="map_adopters", company="Aeolus Wind Services S.r.l.", track="customer",
                how_known="joint project in 2021", by="Marco Ferri", cfg=cfg)
    args.update(kw)
    return report_tie(session, asset, **args)


def test_tip_creates_company_layer2_tie_and_a_weak_lead(session, cfg):
    asset = _asset(session)
    rel, hyp = _tip(session, asset, cfg, since="2021", country="it", type="collaborative_project")
    assert rel.source_layer == 2 and rel.asset_id == asset.id and rel.reported_by == "Marco Ferri"
    assert rel.how_known == "joint project in 2021" and rel.start_date == "2021"
    assert rel.company.country == "IT" and rel.verified_at is None
    assert hyp.strength.value == "weak" and hyp.model == TIP_MODEL
    assert "to test in an interview" in hyp.hypothesised_need  # a lead, never a need (rule 4)
    assert hyp.evidence[0]["ref"] == f"relationship:{rel.id} (layer 2, tacit)"  # grounded (rule 1)
    assert tips_for(session, asset.id) == [rel]


def test_same_tip_twice_and_entity_resolution(session, cfg):
    asset = _asset(session)
    session.add(Company(name="Aeolus Wind Services", normalized_name="aeolus wind services"))
    session.commit()
    _tip(session, asset, cfg)
    rel, hyp = _tip(session, asset, cfg)
    assert hyp is None
    assert session.query(Company).count() == 1 and session.query(Relationship).count() == 1
    _, hyp2 = _tip(session, asset, cfg, track="producer")  # other list: a second lead
    assert hyp2 is not None and session.query(NeedHypothesis).count() == 2


@pytest.mark.parametrize("kw, msg", [
    (dict(stage="screen"), "entering matching"),
    (dict(stage="parked"), "entering matching"),
    (dict(company=" "), "name the company"),
    (dict(track="friend"), "has the problem"),
    (dict(how_known=""), "how you know"),
    (dict(how_known="x" * 600), "under 500"),
    (dict(how_known="ask mario.rossi@aeolus.example"), "email"),
    (dict(how_known="call +39 02 1234 5678"), "phone"),
    (dict(since="last year"), "year"),
    (dict(country="Italy"), "two-letter"),
    (dict(type="friendship"), "kind of tie"),
])
def test_tip_refusals(session, cfg, kw, msg):
    asset = _asset(session)
    with pytest.raises(TieError, match=msg):
        _tip(session, asset, cfg, **kw)
    assert session.query(Relationship).count() == 0


def test_years_are_not_phone_numbers(session, cfg):
    asset = _asset(session)
    rel, _ = _tip(session, asset, cfg, how_known="projects 2019-2021 and 2022-2024")
    assert rel.id is not None


def test_verification_needs_someone_else(session, cfg):
    asset = _asset(session)
    rel, _ = _tip(session, asset, cfg)
    with pytest.raises(TieError, match="other than the reporter"):
        verify_tie(session, rel, by="Marco Ferri")
    verify_tie(session, rel, by="Giulia Bassi")
    assert rel.verified_by == "Giulia Bassi" and rel.verified_at is not None
    with pytest.raises(TieError, match="already verified"):
        verify_tie(session, rel, by="Giulia Bassi")


def test_tip_survives_hypothesis_regeneration(session, cfg):
    asset = _asset(session)
    _, hyp = _tip(session, asset, cfg)
    save_need_hypotheses(session, asset, [])
    left = session.execute(select(NeedHypothesis)).scalars().all()
    assert [h.id for h in left] == [hyp.id]


def test_tip_hypothesis_passes_the_grounding_audit(session, cfg):
    asset = _asset(session)
    _tip(session, asset, cfg)
    audit = audit_asset(session, asset.id)
    assert not [v for v in audit.violations if "hypothesis" in v]
