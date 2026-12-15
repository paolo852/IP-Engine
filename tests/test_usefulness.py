"""Usefulness measured in ordinary use (T32)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from forge.causes import load_causes_config
from forge.config import ConfigError, load_recalibration_config, load_scoring_config
from forge.db.models import (
    Asset,
    AssetOutcome,
    AssetType,
    CommitteeDecision,
    Company,
    DecisionType,
    DiagnosisSnapshot,
    NeedHypothesis,
    NeedOutcome,
    NeedValidation,
    Opportunity,
    OutcomeType,
    ScreeningCheck,
    Strength,
    Track,
)
from forge.recalibration import run_recalibration
from forge.usefulness import auc, auc_interval, load_usefulness_config, measure_usefulness, wilson

CFG = load_usefulness_config("config/usefulness.yaml")
RCFG = load_recalibration_config("config/recalibration.yaml")
CCFG = load_causes_config("config/causes.yaml")
T0 = datetime(2026, 1, 10, tzinfo=timezone.utc)


def _measure(session, now=None):
    return measure_usefulness(session, cfg=CFG, recal_cfg=RCFG, causes_cfg=CCFG,
                              now=now or T0 + timedelta(days=200))


def _asset(session, title="A", created=T0):
    a = Asset(asset_type=AssetType.patent, source_layer="L1.test", title=title)
    a.created_at = created
    session.add(a)
    session.commit()
    return a


def _company(session, name):
    c = Company(name=name, normalized_name=name.lower())
    session.add(c)
    session.commit()
    return c


def _hyp(session, asset, company, model="needgen-v1", track=Track.customer):
    session.add(NeedHypothesis(asset_id=asset.id, company_id=company.id, hypothesised_need="may need it",
                               track=track, strength=Strength.weak, evidence=[], model=model))
    session.commit()


def _fit(session, asset, company, outcome=NeedOutcome.need_confirmed, confirmed=True, when=None):
    session.add(NeedValidation(asset_id=asset.id, company_id=company.id, track=Track.customer, outcome=outcome,
                               validated_by="ana", company_confirmed=confirmed, interview_date=when))
    session.commit()


# -- statistics ----------------------------------------------------------------------
def test_wilson_is_honest_at_the_edges():
    r = wilson(0, 0)
    assert r.value is None and r.text() == "no cases yet"
    r = wilson(3, 3)  # 100% on three cases is not "certain"
    assert r.value == 1 and r.high == 1 and r.low < 0.5 and "too few to judge" in r.text()
    r = wilson(0, 20)
    assert r.low == 0 and 0.1 < r.high < 0.2 and r.enough
    big, small = wilson(50, 100), wilson(5, 10)
    assert (big.high - big.low) < (small.high - small.low)  # more cases, narrower interval


def test_auc_and_its_bootstrap_interval_are_repeatable():
    assert auc([0.9, 0.8], [0.1, 0.2]) == 1.0
    assert auc([0.5], [0.5]) == 0.5  # a tie counts one half
    assert auc([0.1], [0.9]) == 0.0
    assert auc([], [0.3]) is None
    kw = dict(confidence=0.95, samples=500, seed=7, min_sample=5)
    a = auc_interval([0.9, 0.7, 0.6, 0.4], [0.5, 0.3, 0.2], **kw)
    b = auc_interval([0.9, 0.7, 0.6, 0.4], [0.5, 0.3, 0.2], **kw)
    assert a == b and a.low <= a.value <= a.high and a.enough
    one = auc_interval([0.9], [0.1], **kw)
    assert "too few to judge" in one.text()
    assert "needs at least one good and one bad" in auc_interval([0.9], [], **kw).text()


def test_config_validation(tmp_path):
    import yaml

    p = tmp_path / "u.yaml"
    for bad in ({"confidence": 1.5}, {"bootstrap_samples": 10}, {"list_origins": {"x": "robot"}},
                {"min_sample": "many"}):
        p.write_text(yaml.safe_dump(dict(CFG, **bad)))
        with pytest.raises(ConfigError):
            load_usefulness_config(p)


# -- 1. companies --------------------------------------------------------------------
def test_companies_by_who_proposed_them(session):
    a = _asset(session)
    eg = [_company(session, f"Graph{i}") for i in range(3)]
    for c in eg:
        _hyp(session, a, c)
    _hyp(session, a, eg[0], track=Track.producer)  # both tracks: still one company
    pub = _company(session, "Public")
    _hyp(session, a, pub, model="discovery-promoted")
    tip = _company(session, "Tip")
    _hyp(session, a, tip, model="researcher-tip")
    direct = _company(session, "Direct")  # interviewed without being on any list
    _fit(session, a, eg[0])
    _fit(session, a, eg[1], outcome=NeedOutcome.need_denied)
    _fit(session, a, eg[2], confirmed=False)  # an unconfirmed note is not a fit record
    _fit(session, a, direct)
    u = _measure(session)
    rows = {r.origin: r for r in u.companies}
    g = rows["engine_graph"]
    assert (g.proposed, g.interviewed, g.fit_record.k, g.confirmed.k) == (3, 3, 2, 1)
    assert rows["engine_public"].proposed == 1 and rows["engine_public"].confirmed.k == 0
    p = rows["person"]
    assert (p.proposed, p.fit_record.k, p.confirmed.k) == (2, 1, 1)
    assert "1 company(ies) were interviewed without being on a list" in u.companies_note
    assert g.confirmed.text().startswith("1/3 = 33%") and "too few to judge" in g.confirmed.text()


# -- 2. applications -----------------------------------------------------------------
def test_applications_beyond_the_inventors(session):
    a = _asset(session)
    use = {"quote": "for blade inspection", "source_ref": "asset:abstract"}
    interview = {"by": "ana", "source_ref": "interview", "status": "sourced"}

    def opp(name, *, inventors=False, req=None, status="active"):
        session.add(Opportunity(asset_id=a.id, application=name, fields={}, created_by="engine",
                                inventors_use=use if inventors else None, requirement=req, status=status))

    opp("Blade inspection", inventors=True)
    opp("Battery monitoring", req=interview)
    opp("Pipeline monitoring", req={"by": "ana", "source_ref": "document:x", "status": "sourced"})
    opp("Toy", status="rejected")
    opp("Engine set", req={"by": "engine", "source_ref": "interview"})  # the Engine cannot confirm itself
    session.commit()
    ap = _measure(session).applications
    assert ap["inventors"]["drafted"] == 1 and ap["beyond"]["drafted"] == 4
    assert ap["beyond"]["confirmed"].k == 1 and ap["beyond"]["rejected"].k == 1
    assert ap["share_beyond"].k == 4 and ap["share_beyond"].n == 5


# -- 3. diagnosis --------------------------------------------------------------------
def _screen(session, asset, reason, source="corrected", at=T0 + timedelta(days=30)):
    session.add(ScreeningCheck(asset_id=asset.id, dormancy_status="stalled", rights_status="clear",
                               inactivity_reason=reason, reason_source=source, checked_by="giulia",
                               checked_at=at))
    session.commit()


def _snap(session, asset, findings, at):
    session.add(DiagnosisSnapshot(asset_id=asset.id, findings=findings, trigger="manual", taken_at=at))
    session.commit()


def test_diagnosis_against_the_tto_reason_uses_only_earlier_snapshots(session):
    hit_barrier = _asset(session, "Barrier hit")
    _snap(session, hit_barrier, {"low_maturity": "indicated"}, T0)
    _screen(session, hit_barrier, "low_maturity", source="engine_confirmed")
    hit_cause = _asset(session, "Cause hit")  # TTO named a barrier; its cause was flagged
    _snap(session, hit_cause, {"team_engagement": "unknown", "cause:team": "indicated"}, T0)
    _screen(session, hit_cause, "team_engagement")
    miss = _asset(session, "Missed")
    _snap(session, miss, {"cause:market": "not_indicated"}, T0)
    _snap(session, miss, {"cause:market": "indicated"}, T0 + timedelta(days=60))  # AFTER: not used
    _screen(session, miss, "market")
    late = _asset(session, "Only later snapshot")
    _snap(session, late, {"cause:market": "indicated"}, T0 + timedelta(days=60))
    _screen(session, late, "market")
    unknown = _asset(session, "Open")
    _screen(session, unknown, "unknown", source="unknown")
    d = _measure(session).diagnosis
    assert (d["flagged_before"].k, d["flagged_before"].n) == (2, 3)
    assert [m["title"] for m in d["misses"]] == ["Missed"]
    assert d["no_snapshot"] == 1 and d["open"] == 1
    assert (d["tto_kept_engine_reason"].k, d["tto_kept_engine_reason"].n) == (1, 4)


# -- 4. ranking ----------------------------------------------------------------------
def _outcome(session, asset, outcome, at):
    session.add(AssetOutcome(asset_id=asset.id, outcome=outcome, recorded_by="c", recorded_at=at))
    session.commit()


def test_ranking_against_later_outcomes(session):
    cases = [("g1", OutcomeType.licensed, "0.800", "advance", 0.7),
             ("g2", OutcomeType.spun_out, "0.700", "advance", 0.4),
             ("b1", OutcomeType.abandoned, "0.300", "park", 0.5),
             ("b2", OutcomeType.parked, "0.750", "advance", 0.2),
             ("b3", OutcomeType.parked, "0.200", "release", None)]
    for title, out, score, rec, vscore in cases:
        a = _asset(session, title)
        _snap(session, a, {"priority:recommendation": rec, "priority:score": score}, T0)
        # a later snapshot must not be read (it would know the outcome)
        _snap(session, a, {"priority:recommendation": "advance", "priority:score": "0.990"},
              T0 + timedelta(days=90))
        if vscore is not None:
            session.add(CommitteeDecision(asset_id=a.id, decision=DecisionType.sprint, engine_score=vscore,
                                          decided_by="c", decided_at=T0 + timedelta(days=1),
                                          engine_path="licensing", path="licensing" if title != "b2" else "park"))
        _outcome(session, a, out, T0 + timedelta(days=60))
    pending = _asset(session, "pending")  # not terminal: ignored
    _snap(session, pending, {"priority:recommendation": "advance", "priority:score": "0.1"}, T0)
    _outcome(session, pending, OutcomeType.in_progress, T0 + timedelta(days=60))
    rk = _measure(session).ranking
    # good 0.8, 0.7 vs bad 0.3, 0.75, 0.2 -> 5 of 6 pairs right
    assert rk["priority_auc"].value == pytest.approx(5 / 6)
    assert rk["priority_auc"].n_good == 2 and rk["priority_auc"].n_bad == 3
    # ventureability: good 0.7, 0.4 vs bad 0.5, 0.2 -> 3 of 4
    assert rk["ventureability_auc"].value == pytest.approx(3 / 4)
    assert (rk["advance_ended_well"].k, rk["advance_ended_well"].n) == (2, 3)
    assert (rk["park_release_ended_badly"].k, rk["park_release_ended_badly"].n) == (2, 2)
    assert (rk["committee_agreement"].k, rk["committee_agreement"].n) == (3, 4)


# -- 5. speed ------------------------------------------------------------------------
def test_days_to_first_confirmed_need(session):
    c = _company(session, "Co")
    fast = _asset(session, "fast")
    _fit(session, fast, c, when=date(2026, 2, 9))      # 30 days
    _fit(session, fast, c, when=date(2026, 4, 1))      # later: not the first
    slow = _asset(session, "slow")
    _fit(session, slow, c, when=date(2026, 4, 20))     # 100 days
    denied = _asset(session, "denied")
    _fit(session, denied, c, outcome=NeedOutcome.need_denied, when=date(2026, 2, 1))
    sp = _measure(session, now=T0 + timedelta(days=150)).speed
    assert sp["reached"] == 2 and sp["median_days"] == 65 and sp["q1_days"] == 30 and sp["q3_days"] == 100
    assert sp["waiting"] == 1 and sp["waiting_median_days"] == 150


def test_empty_portfolio_says_so(session):
    u = _measure(session)
    assert all(r.proposed == 0 for r in u.companies)
    assert u.ranking["priority_auc"].value is None and u.speed["median_days"] is None
    j = u.to_json()
    assert j["ranking"]["priority_auc"]["text"].startswith("needs at least one")


# -- recalibration -------------------------------------------------------------------
def test_recalibration_stores_the_numbers(session):
    u = _measure(session).to_json()
    res = run_recalibration(session, scoring_config=load_scoring_config("config/scoring.yaml"), config=RCFG,
                            usefulness=u)
    from forge.db.models import RecalibrationLog

    row = session.get(RecalibrationLog, res.id)
    assert row.usefulness["confidence"] == CFG["confidence"] and "ranking" in row.usefulness


# -- page, JSON, CLI -----------------------------------------------------------------
from .test_web import client, seeded  # noqa: E402,F401


def test_usefulness_page_and_json(client, seeded):
    r = client.get("/usefulness")
    assert r.status_code == 200
    for part in ("Companies: who proposed them", "Beyond the inventors", "TTO confirmed",
                 "Ranking against later outcomes", "first confirmed need", "Read with care"):
        assert part in r.text
    assert 'href="/usefulness"' in r.text  # in the sidebar
    j = client.get("/usefulness.json").json()
    assert {"companies", "applications", "diagnosis", "ranking", "speed"} <= set(j)
    assert j["confidence"] == CFG["confidence"]
    assert "Needs by where they came from" in r.text  # the demo has partner and interview Needs


def test_cli_usefulness_and_recalibrate(session, capsys):
    from forge.cli import main

    _asset(session)
    assert main(["usefulness"]) == 0
    out = capsys.readouterr().out
    assert "Priority AUC" in out and "Engine-committee agreement" in out
    assert main(["usefulness", "--json"]) == 0
    assert '"ranking"' in capsys.readouterr().out
    assert main(["recalibrate"]) == 0
    assert "usefulness numbers stored" in capsys.readouterr().out


def test_een_requests_need_their_reference_and_are_measured_by_source(session):
    import pytest as _pt

    from forge.workspace import WorkspaceError, create_capability, create_need, move_match, propose_match

    with _pt.raises(WorkspaceError, match="profile reference"):
        create_need(session, title="Leak sensing", problem="we need to detect H2 leaks early",
                    source="een_request", entered_by="ana")
    een = create_need(session, title="Leak sensing", problem="we need to detect H2 leaks early",
                      source="een_request", source_ref=" TRDE20240312001 ", entered_by="ana")
    assert een.status == "validated" and een.source_ref == "TRDE20240312001"
    other = create_need(session, title="Cooling", problem="cabinets overheat", source="interview", entered_by="ana")
    cap = create_capability(session, title="Printed H2 sensor", description="detects hydrogen leaks",
                            kind="result", opened_by="ana")
    m = propose_match(session, een, cap, proposed_by="ana")
    move_match(session, m, "in_dialogue", actor="ana")
    move_match(session, m, "direction_decided", actor="ana", text="pilot at the company")
    propose_match(session, other, cap, proposed_by="ana")
    ns = _measure(session).need_sources
    assert ns["een_request"]["needs"] == 1 and ns["een_request"]["solved"].k == 1
    assert ns["interview"]["needs"] == 1 and ns["interview"]["solved"].k == 0
    assert "need_sources" in _measure(session).to_json()
