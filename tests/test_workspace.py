"""Matching Workspace (Excellence §1.2.2): Need / Capability / Match."""

from __future__ import annotations

from dataclasses import replace

import pytest

from forge.config import load_governance_config
from forge.governance import DataProtectionError, Principal
from forge.repository import save_asset
from forge.workspace import (
    WorkspaceError,
    add_note,
    can_see,
    capability_from_asset,
    create_capability,
    create_need,
    draft_needs_from_roadmaps,
    evaluation,
    move_match,
    propose_match,
    registers,
    suggest_capabilities,
    suggest_needs,
    validate_need,
)

from .synthetic.assets import synthetic_patent_bundle

GOV = load_governance_config("config/governance.yaml")


def _need(session, **over):
    kw = dict(title="Cut rack power in AI clusters", problem="photonic interconnect energy per bit too high",
              source="interview", entered_by="fellow", company_name="Nordic Hyperscale Data AB")
    kw.update(over)
    return create_need(session, **kw)


def _cap(session, **over):
    kw = dict(title="Micro-ring photonic interconnect", description="low energy per bit photonic links",
              kind="competence", opened_by="Prof. Rossi")
    kw.update(over)
    return create_capability(session, **kw)


# -- Needs -------------------------------------------------------------------
def test_needs_from_companies_are_validated_ai_drafts_are_not(session):
    assert _need(session).status == "validated"
    draft = _need(session, source="ai_draft", title="Implied by roadmap: photonics")
    assert draft.status == "draft" and draft.validated_by is None


def test_a_draft_cannot_be_matched_until_a_person_validates_it(session):
    draft = _need(session, source="ai_draft")
    cap = _cap(session)
    with pytest.raises(WorkspaceError, match="validate it before matching"):
        propose_match(session, draft, cap, proposed_by="engine")
    assert suggest_needs(session, cap) == []           # drafts are never suggested either
    validate_need(session, draft, by="T2M practitioner")
    assert propose_match(session, draft, cap, proposed_by="engine").state == "proposed"


def test_roadmap_drafts_are_created_once_and_stay_drafts(session):
    n = draft_needs_from_roadmaps(session)
    assert n > 0 and draft_needs_from_roadmaps(session) == 0  # idempotent
    from forge.db.models import WsNeed

    assert {x.status for x in session.query(WsNeed)} == {"draft"}


# -- suggestions both ways ----------------------------------------------------
def test_suggestions_work_in_both_directions_with_shared_terms(session):
    need = _need(session)
    cap = _cap(session)
    _cap(session, title="Soil moisture probes", description="irrigation scheduling")
    [s] = suggest_needs(session, cap)                       # technology push
    assert s.item.id == need.id and {"photonic", "energy"} <= set(s.shared)
    pulls = suggest_capabilities(session, need)             # market pull
    assert [x.item.id for x in pulls] == [cap.id]
    propose_match(session, need, cap, proposed_by="engine")
    assert suggest_capabilities(session, need) == []        # already matched -> not suggested again


def test_capability_from_an_asset_carries_its_markets(session):
    asset = save_asset(session, synthetic_patent_bundle())
    cap = capability_from_asset(session, asset, opened_by="t2m", gov=GOV)
    assert cap.asset_id == asset.id and cap.kind == "result" and not cap.confidential
    assert capability_from_asset(session, asset, opened_by="t2m") .id == cap.id  # re-used


# -- the Match record ---------------------------------------------------------
def test_match_moves_through_explicit_states_with_a_logged_record(session):
    m = propose_match(session, _need(session), _cap(session), proposed_by="engine")
    with pytest.raises(WorkspaceError, match="cannot go from proposed to converted"):
        move_match(session, m, "converted", actor="t2m", text="licence")
    move_match(session, m, "in_dialogue", actor="Fellow")
    add_note(session, m, actor="Fellow", text="Call with Nordic: power cap is 40 kW per rack")
    with pytest.raises(WorkspaceError, match="direction decided"):
        move_match(session, m, "direction_decided", actor="committee")
    move_match(session, m, "direction_decided", actor="committee", text="co-development with Nordic")
    move_match(session, m, "converted", actor="TTO", text="co-development agreement signed")
    assert m.direction == "co-development with Nordic"
    kinds = [(e.kind, e.to_state) for e in m.events]
    assert kinds == [("state", "proposed"), ("state", "in_dialogue"), ("note", None),
                     ("state", "direction_decided"), ("state", "converted")]
    ev = evaluation(session)
    assert ev["converted"] == 1 and ev["reached_dialogue"] == 1


def test_archiving_needs_a_reason_and_can_be_reopened(session):
    m = propose_match(session, _need(session), _cap(session), proposed_by="engine")
    with pytest.raises(WorkspaceError, match="reason"):
        move_match(session, m, "archived", actor="t2m")
    move_match(session, m, "archived", actor="t2m", text="company changed supplier")
    assert m.archive_reason == "company changed supplier"
    move_match(session, m, "proposed", actor="t2m", text="new plant announced")
    assert evaluation(session)["reached_dialogue"] == 0


# -- registers ---------------------------------------------------------------
def test_validated_needs_without_a_solution_stay_open_as_briefs(session):
    need = _need(session)
    cap = _cap(session)
    assert [n.id for n in registers(session).open_briefs] == [need.id]
    m = propose_match(session, need, cap, proposed_by="engine")
    assert [n.id for n in registers(session).open_briefs] == [need.id]  # proposed is not a solution
    move_match(session, m, "in_dialogue", actor="f")
    move_match(session, m, "direction_decided", actor="c", text="licensing")
    assert registers(session).open_briefs == []


def test_watch_list_register_shows_reawakening_conditions(session):
    from forge.workflow import park

    asset = save_asset(session, synthetic_patent_bundle())
    park(session, asset, kind="watch", reason="no adopter yet", condition="EU call opens", created_by="t2m")
    [rec] = registers(session).watch_list
    assert rec.condition == "EU call opens"


# -- confidentiality ---------------------------------------------------------
def test_disclosures_are_confidential_and_synthetic_only_in_development(session):
    with pytest.raises(DataProtectionError, match="synthetic"):
        _cap(session, kind="disclosure", gov=GOV)
    cap = _cap(session, kind="disclosure", gov=GOV, synthetic=True, opened_by="Prof. Rossi")
    assert cap.confidential
    assert can_see(Principal("Prof. Rossi", "researcher"), GOV, cap)        # owner
    assert can_see(Principal("tto", "tto"), GOV, cap)                       # view_confidential
    assert not can_see(Principal("a", "analyst"), GOV, cap)
    assert not can_see(Principal("p", "partner"), GOV, cap)
    prod = replace(GOV, mode="production_eu")
    assert _cap(session, kind="disclosure", gov=prod, title="Real disclosure").confidential


def test_validation_errors(session):
    with pytest.raises(WorkspaceError, match="source"):
        _need(session, source="rumour")
    with pytest.raises(WorkspaceError, match="kind"):
        _cap(session, kind="vibes")
