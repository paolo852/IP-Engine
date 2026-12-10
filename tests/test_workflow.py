"""The five-step flow: gates, fit gate, committee, sprints, park/watch/release."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from forge.config import load_trl_config
from forge.db.models import CommitteeDecision, NeedOutcome, StageEvent
from forge.fit import fit_gate, missing_for_gate, record_fit
from forge.graph import resolve_company
from forge.repository import save_asset
from forge.sprints import current_sprint, load_sprints_config
from forge.validation import record_trl_check
from forge.workflow import (
    GateError,
    advance,
    agreement_rate,
    committee_decide,
    exclude,
    get_stage,
    next_action,
    park,
    pipeline,
    record_screening,
    reopen,
    send_back,
    sprint_pass_gate,
    sprint_stop,
)

from .synthetic.assets import synthetic_patent_bundle
from .test_routing import COMPLETE

TRL = load_trl_config("config/trl.yaml")
SPECS = load_sprints_config()
TODAY = date(2026, 12, 10)


def _screened(session, **over):
    asset = save_asset(session, synthetic_patent_bundle())
    kw = dict(dormancy_status="stalled", rights_status="clear", know_how_holder="Prof. A. Rossi",
              inactivity_reason="no_validated_demand", reason_source="engine_confirmed",
              checked_by="tto")
    kw.update(over)
    record_screening(session, asset, **kw)
    return asset


def _with_adopters(session, asset):
    from forge.matching import NeedHypothesisDraft, save_need_hypotheses
    from forge.db.models import Strength, Track

    company, _ = resolve_company(session, name="Aurora Photonics GmbH")
    session.flush()
    save_need_hypotheses(session, asset, [NeedHypothesisDraft(
        company_id=company.id, track=Track.producer, strength=Strength.medium,
        hypothesised_need="Hypothesis (unvalidated): Aurora", evidence=[{"kind": "graph", "ref": "x"}],
    )])
    return company


def _to_decide(session):
    asset = _screened(session)
    company = _with_adopters(session, asset)
    advance(session, asset, actor="t2m")                 # -> map_adopters
    advance(session, asset, actor="t2m")                 # -> validate
    record_fit(session, asset, company_id=company.id, adopter_role="producer",
               outcome=NeedOutcome.need_confirmed, validated_by="fellow", **COMPLETE)
    record_trl_check(session, asset, trl_band="6-9", recorded_by="inv")
    advance(session, asset, actor="t2m")                 # -> decide (fit gate passed)
    return asset


# -- Step 1 ----------------------------------------------------------------
def test_new_assets_start_in_screen_and_cannot_skip_the_tto(session):
    asset = save_asset(session, synthetic_patent_bundle())
    assert get_stage(session, asset.id) == "screen"
    with pytest.raises(GateError, match="TTO has not yet confirmed"):
        advance(session, asset, actor="t2m")


def test_unresolved_co_ownership_blocks_outreach(session):
    asset = _screened(session, rights_status="co_ownership_unresolved")
    with pytest.raises(GateError, match="co-ownership must be resolved"):
        advance(session, asset, actor="t2m")


def test_missing_know_how_holder_blocks(session):
    asset = _screened(session, know_how_holder="")
    with pytest.raises(GateError, match="know-how"):
        advance(session, asset, actor="t2m")


def test_an_unknown_reason_stays_open_but_does_not_block(session):
    asset = _screened(session, inactivity_reason="unknown", reason_source="unknown")
    _with_adopters(session, asset)
    assert advance(session, asset, actor="t2m") == "map_adopters"


def test_not_dormant_assets_are_excluded(session):
    asset = _screened(session, dormancy_status="active_development")
    assert "Not dormant" in next_action(session, asset.id).what
    exclude(session, asset, actor="tto")
    assert get_stage(session, asset.id) == "excluded"


# -- Steps 2-3 ---------------------------------------------------------------
def test_map_adopters_needs_named_adopters(session):
    asset = _screened(session)
    advance(session, asset, actor="t2m")
    with pytest.raises(GateError, match="no named adopters"):
        advance(session, asset, actor="t2m")


def test_fit_gate_refuses_interest_without_a_complete_confirmed_record(session):
    asset = _screened(session)
    company = _with_adopters(session, asset)
    advance(session, asset, actor="t2m")
    advance(session, asset, actor="t2m")
    v = record_fit(session, asset, company_id=company.id, adopter_role="customer",
                   outcome=NeedOutcome.need_confirmed, validated_by="fellow",
                   problem="too slow", company_confirmed=False)
    missing = missing_for_gate(v)
    assert "no dated interview" in missing and "summary not yet confirmed by the company" in missing
    assert not fit_gate(session, asset.id).ok
    with pytest.raises(GateError, match="Aurora Photonics GmbH"):
        advance(session, asset, actor="t2m")


def test_fit_gate_passes_on_a_complete_confirmed_record(session):
    asset = _to_decide(session)
    assert get_stage(session, asset.id) == "decide"
    assert "committee" in next_action(session, asset.id).who.lower()


# -- Step 4 ------------------------------------------------------------------
def test_committee_starts_a_sprint_and_records_the_engine_suggestion(session):
    asset = _to_decide(session)
    committee_decide(session, asset, path="licensing_sprint", decided_by="committee",
                     trl_cfg=TRL, sprint_specs=SPECS, sprint_lead="M. Bianchi (TTO)",
                     readiness="ready", vehicle="existing", today=TODAY)
    assert get_stage(session, asset.id) == "execute"
    decision = session.query(CommitteeDecision).one()
    assert decision.path == "licensing_sprint" and decision.engine_path == "licensing_sprint"
    assert agreement_rate(session) == (1, 1)
    sprint = current_sprint(session, asset.id)
    assert sprint.lead == "M. Bianchi (TTO)" and sprint.due_on == TODAY + timedelta(days=56)
    assert [g.due_on for g in sprint.gates] == [TODAY + timedelta(days=d) for d in (14, 35, 56)]


def test_committee_must_name_a_lead(session):
    asset = _to_decide(session)
    with pytest.raises(GateError, match="names the responsible person"):
        committee_decide(session, asset, path="venture_sprint", decided_by="c", trl_cfg=TRL,
                         sprint_specs=SPECS)


def test_committee_disagreement_is_measured(session):
    asset = _to_decide(session)
    committee_decide(session, asset, path="codevelopment_sprint", decided_by="c", trl_cfg=TRL,
                     sprint_specs=SPECS, sprint_lead="lead", today=TODAY)
    assert agreement_rate(session) == (0, 1)


def test_committee_can_only_decide_after_the_fit_gate(session):
    asset = _screened(session)
    with pytest.raises(GateError, match="passed the fit gate"):
        committee_decide(session, asset, path="park", decided_by="c", trl_cfg=TRL)


# -- Step 5 ------------------------------------------------------------------
def test_passing_every_gate_completes_with_the_output(session):
    asset = _to_decide(session)
    committee_decide(session, asset, path="licensing_sprint", decided_by="c", trl_cfg=TRL,
                     sprint_specs=SPECS, sprint_lead="lead", today=TODAY)
    sprint_pass_gate(session, asset, by="lead")
    sprint_pass_gate(session, asset, by="lead")
    with pytest.raises(ValueError, match="output achieved"):
        sprint_pass_gate(session, asset, by="lead")
    sprint_pass_gate(session, asset, by="lead", output="Non-exclusive licence signed with Aurora")
    assert get_stage(session, asset.id) == "done"
    assert current_sprint(session, asset.id).output.startswith("Non-exclusive")


def test_stopping_a_sprint_parks_with_its_reason(session):
    asset = _to_decide(session)
    committee_decide(session, asset, path="venture_sprint", decided_by="c", trl_cfg=TRL,
                     sprint_specs=SPECS, sprint_lead="lead", today=TODAY)
    sprint_stop(session, asset, by="lead", note="no team found by day 14", today=TODAY)
    assert get_stage(session, asset.id) == "parked"
    from forge.workflow import open_park_record

    rec = open_park_record(session, asset.id)
    assert "no team found" in rec.reason and rec.condition and rec.review_date
    assert next_action(session, asset.id, today=TODAY).what.startswith("Review:")


def test_rerouting_a_sprint_returns_to_the_committee(session):
    asset = _to_decide(session)
    committee_decide(session, asset, path="venture_sprint", decided_by="c", trl_cfg=TRL,
                     sprint_specs=SPECS, sprint_lead="lead", today=TODAY)
    sprint_stop(session, asset, by="lead", note="a licensee appeared", reroute=True)
    assert get_stage(session, asset.id) == "decide"


def test_overdue_gate_is_flagged(session):
    asset = _to_decide(session)
    committee_decide(session, asset, path="licensing_sprint", decided_by="c", trl_cfg=TRL,
                     sprint_specs=SPECS, sprint_lead="lead", today=TODAY)
    act = next_action(session, asset.id, today=TODAY + timedelta(days=20))
    assert act.overdue and "asset package" in act.what


# -- park / watch / release ---------------------------------------------------
def test_park_needs_a_condition_and_reopening_needs_new_evidence(session):
    asset = _screened(session)
    with pytest.raises(GateError, match="testable condition"):
        park(session, asset, kind="park", reason="no adopter", created_by="t2m")
    park(session, asset, kind="watch", reason="no adopter yet", created_by="t2m",
         condition="an EU call on grid storage opens", today=TODAY)
    act = next_action(session, asset.id, today=TODAY)
    assert act.due == TODAY + timedelta(days=91) and "EU call" in act.what
    with pytest.raises(GateError, match="new evidence"):
        reopen(session, asset, actor="t2m", new_evidence="")
    reopen(session, asset, actor="t2m", new_evidence="call opened 2027-03")
    assert get_stage(session, asset.id) == "validate"  # back to the fit gate


def test_release_needs_university_approval(session):
    asset = _screened(session)
    with pytest.raises(GateError, match="university's approval"):
        park(session, asset, kind="release", reason="no route", created_by="tto")
    park(session, asset, kind="release", reason="no route", created_by="tto", approved_by="Rector")
    assert get_stage(session, asset.id) == "released"


def test_send_back_needs_a_reason_and_every_move_is_logged(session):
    asset = _to_decide(session)
    with pytest.raises(GateError, match="why"):
        send_back(session, asset, "validate", actor="committee", note="")
    send_back(session, asset, "validate", actor="committee", note="interview the producer too")
    moves = [(e.from_stage, e.to_stage) for e in session.query(StageEvent).order_by(StageEvent.at)]
    assert moves == [("screen", "map_adopters"), ("map_adopters", "validate"),
                     ("validate", "decide"), ("decide", "validate")]


def test_pipeline_groups_assets_by_stage(session):
    a = _screened(session)
    b = save_asset(session, synthetic_patent_bundle())
    _with_adopters(session, a)
    advance(session, a, actor="t2m")
    board = pipeline(session, today=TODAY)
    assert [x.id for x, _ in board["map_adopters"]] == [a.id]
    assert b.id in [x.id for x, _ in board["screen"]]
