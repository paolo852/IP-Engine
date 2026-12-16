"""Prioritisation that tells assets apart (T30)."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace as NS

import pytest

from forge.causes import CauseInputs, diagnose_causes, load_causes_config
from forge.db.models import DiagnosisSnapshot
from forge.diagnosis import BarrierFinding, Diagnosis, Finding
from forge.priority import (
    FACTORS,
    PriorityConfigError,
    PriorityInputs,
    load_priority_config,
    portfolio_priorities,
    prioritise,
    priority_for,
    rank,
)

CFG = load_priority_config("config/priority.yaml")
CCFG = load_causes_config("config/causes.yaml")
WORDS = CCFG["outside_lab_words"]


def _diag(**statuses):
    return Diagnosis(asset_id=None, title="t", as_of=date(2026, 1, 1), findings=[
        BarrierFinding(barrier=b, label=b, status=Finding(s), detail="d") for b, s in statuses.items()])


def _fact(ftype, statement="s", quote="q", **details):
    return NS(fact_type=ftype, statement=statement, quote=quote, details=details, created_by="engine", status="active")


def _inp(title="A", *, diag=None, facts=(), opps=(), fits=(), screening=None, trl=None, market=None,
         companies=None, residual=None, patent=True):
    diag = diag or _diag()
    ci = CauseInputs(diagnosis=diag, facts=list(facts), opportunities=list(opps), fits=list(fits),
                     screening=screening)
    return PriorityInputs(asset=NS(id=title, title=title), diagnosis=diag, causes=diagnose_causes(ci, CCFG),
                          cause_inputs=ci, trl=trl, market_pull=market, companies=companies or {},
                          residual_years=residual, residual_applicable=patent)


def _p(inp):
    return prioritise(inp, CFG, outside_lab_words=WORDS)


SCREEN_OK = NS(rights_status="clear", know_how_holder="Prof. Invented", inactivity_reason="unknown",
               checked_by="giulia")
SOURCED_MEETS = (NS(application="Blade inspection", status="active", requirement={"status": "sourced", "by": "ana"}),
                 {"status": "meets", "text": "Meets it: demonstrated 1.2 vs required at most 2."})
FIELD = [(_fact("performance", "1.2 nT", "1.2 nT", conditions="field trial"), "Report")]
STRONG_COMPANIES = {"a": ("confirmed_need", "nv:1"), "b": ("graph_tie", "nh:1"), "c": ("graph_tie", "nh:2")}
FIT = NS(company=NS(name="A"), interview_date=None, validated_by="ana", id=1)


def test_config_validation(tmp_path):
    import yaml

    assert set(CFG["weights"]) == set(FACTORS)
    bad = dict(CFG, weights=dict(CFG["weights"], team=0.5))
    p = tmp_path / "p.yaml"
    p.write_text(yaml.safe_dump(bad))
    with pytest.raises(PriorityConfigError):
        load_priority_config(p)
    bad = dict(CFG, recommendation=dict(CFG["recommendation"], park_below=0.9))
    p.write_text(yaml.safe_dump(bad))
    with pytest.raises(PriorityConfigError):
        load_priority_config(p)


def test_nothing_known_is_investigate_not_a_number():
    p = _p(_inp())
    assert p.recommendation == "investigate" and p.score is None and p.coverage == 0
    assert "too little to rank" in p.reason
    # the filing date alone could turn it into a release candidate: that is what to ask first
    assert p.decisive["factor"] == "residual_life" and p.decisive["flips"]
    # for a non-patent nothing alone can flip it: the heaviest unknown is named, and said not to flip
    q = _p(_inp(patent=False))
    assert q.decisive["factor"] == "companies" and not q.decisive["flips"]
    assert all(f.value is None for f in p.factors)


def test_strong_asset_is_advance_with_its_reasons():
    p = _p(_inp(facts=FIELD, opps=[SOURCED_MEETS], fits=[FIT], screening=SCREEN_OK, companies=STRONG_COMPANIES,
                residual=(14.0, "asset.key_dates.filing_date=2020-01-01"), market=(0.7, "roadmap")))
    assert p.recommendation == "advance" and p.score >= CFG["recommendation"]["advance_at"]
    assert p.factor("performance_gap").by == "ana" and p.factor("prototype").value == 1.0
    assert "strongest:" in p.reason
    assert p.coverage == 1.0 and p.decisive is None


def test_unknown_factors_are_left_out_not_counted_as_zero():
    known_only = _p(_inp(screening=SCREEN_OK, companies=STRONG_COMPANIES, facts=FIELD,
                         residual=(14.0, "x"), opps=[SOURCED_MEETS]))
    assert known_only.factor("market_signals").value is None
    assert known_only.score > 0.8  # the unknown market factor did not drag it down
    assert known_only.coverage == pytest.approx(0.9)


def test_little_protection_left_and_no_confirmed_need_is_a_release_candidate():
    p = _p(_inp(residual=(1.0, "asset.key_dates.filing_date=2007-01-01"), screening=SCREEN_OK))
    assert p.recommendation == "release" and "little protection left" in p.reason
    # with a confirmed need the same asset is not released
    p2 = _p(_inp(residual=(1.0, "x"), screening=SCREEN_OK, fits=[FIT], companies={"a": ("confirmed_need", "nv")}))
    assert p2.recommendation != "release"


def test_low_priority_with_coverage_is_park_and_non_patents_skip_residual_life():
    weak = dict(screening=NS(rights_status="co_ownership_unresolved", know_how_holder=None,
                             inactivity_reason="unknown", checked_by="g"),
                diag=_diag(team_engagement="indicated"),
                opps=[(SOURCED_MEETS[0], {"status": "short", "text": "Short by 3"})],
                companies={"x": ("public_source", "cc:1")}, market=(0.5, "m"))
    p = _p(_inp(patent=False, **weak))
    assert not p.factor("residual_life").applicable and p.recommendation in ("park", "release")
    assert p.score < CFG["recommendation"]["park_below"]


def test_structural_cause_blocks_advance():
    diag = _diag(capital_intensity="indicated")
    p = _p(_inp(diag=diag, facts=FIELD, opps=[SOURCED_MEETS], fits=[FIT], screening=SCREEN_OK,
                companies=STRONG_COMPANIES, residual=(14.0, "x"), market=(0.9, "m")))
    assert p.factor("surmountability").value == CFG["values"]["surmountability"]["structural"]
    assert p.recommendation == "investigate"


def test_decisive_missing_piece_is_one_that_can_flip_the_recommendation():
    # everything known except companies (0.20) and market (0.10); companies could flip it
    p = _p(_inp(facts=FIELD, opps=[SOURCED_MEETS], screening=SCREEN_OK, residual=(14.0, "x")))
    assert p.decisive["factor"] == "companies"
    assert p.decisive["check"] == CFG["checks"]["companies"]


def test_rank_explains_the_cut_and_flags_ties():
    a = _p(_inp("Alpha", facts=FIELD, opps=[SOURCED_MEETS], fits=[FIT], screening=SCREEN_OK,
                companies=STRONG_COMPANIES, residual=(14.0, "x"), market=(0.7, "m")))
    b = _p(_inp("Beta", facts=FIELD, opps=[SOURCED_MEETS], fits=[FIT], screening=SCREEN_OK,
                companies=STRONG_COMPANIES, residual=(14.0, "x"), market=(0.68, "m")))
    c = _p(_inp("Gamma"))  # investigate, nothing known
    d = _p(_inp("Delta", residual=(0.5, "x"), screening=SCREEN_OK))  # release
    sl = rank([d, c, b, a], CFG, 2)
    assert [p.title for p in sl.rows] == ["Alpha", "Beta", "Gamma", "Delta"]
    assert any("too close to call with Beta" in n for n in sl.rows[0].notes)
    assert sl.first_out.title == "Gamma" and "Investigate" in sl.first_out_why and "Beta" in sl.first_out_why
    # a cut between two close assets says a person should choose
    sl1 = rank([a, b], CFG, 1)
    assert "Too close to call" in sl1.first_out_why
    # inside one tier, a mostly-unknown asset does not outrank a well-covered one on its partial score
    thin = _p(_inp("Thin", screening=SCREEN_OK))  # investigate, high score on 25% known
    mid = _p(_inp("Mid", screening=NS(rights_status="restricted", know_how_holder=None, inactivity_reason="unknown",
                                       checked_by="g"), companies={"x": ("public_source", "c")},
                  residual=(10.0, "x"), market=(0.6, "m"), facts=FIELD))
    assert thin.recommendation == mid.recommendation == "investigate" and thin.score > mid.score
    sl2 = rank([thin, mid], CFG, 1)
    assert sl2.rows[0].title == "Mid" and "too little known to rank" in sl2.first_out_why
    # capacity covering everything: no cut
    assert rank([a, b], CFG, 5).first_out is None


def test_from_the_store_snapshot_and_portfolio(session):
    from forge.config import load_diagnosis_config, load_dormancy_config, load_trl_config
    from forge.diagnosis_validation import snapshot_diagnosis
    from forge.enrichment.dossier import read_document
    from forge.workflow import record_screening

    from .test_dossier import GOOD, FakeLLM, _asset, _doc

    cfgs = dict(cfg=load_diagnosis_config("config/diagnosis.yaml"), trl_cfg=load_trl_config("config/trl.yaml"),
                dormancy_cfg=load_dormancy_config("config/dormancy.yaml"))
    asset = _asset(session)
    asset.key_dates = {"filing_date": "2018-05-01"}
    read_document(session, _doc(session, asset), FakeLLM(GOOD))
    record_screening(session, asset, dormancy_status="stalled", rights_status="clear", know_how_holder="Prof. X",
                     inactivity_reason="unknown", reason_source="unknown", checked_by="giulia")
    session.commit()
    p = priority_for(session, asset, diagnosis_cfgs=cfgs, causes_cfg=CCFG, cfg=CFG, today=date(2026, 1, 1))
    assert p.factor("rights_clarity").value == 1.0 and p.factor("rights_clarity").by == "giulia"
    assert p.factor("prototype").value == 1.0  # the field trial in the dossier
    assert "~12.3 years" in p.factor("residual_life").basis
    # confidential document: the factor still counts, its words are withheld
    hidden = priority_for(session, asset, diagnosis_cfgs=cfgs, causes_cfg=CCFG, cfg=CFG, may_see=lambda d: False)
    assert "Synthetic" not in hidden.factor("prototype").basis and hidden.factor("prototype").value == 1.0
    sl = portfolio_priorities(session, diagnosis_cfgs=cfgs, causes_cfg=CCFG, cfg=CFG, capacity=1)
    assert sl.rows and sl.rows[0].title == asset.title
    snap = snapshot_diagnosis(session, asset, trigger="manual", causes_cfg=CCFG, **cfgs)
    session.commit()
    stored = session.get(DiagnosisSnapshot, snap.id).findings
    assert stored["priority:recommendation"] in ("advance", "investigate", "park", "release")
    assert "priority:coverage" in stored


# -- T36: the recommendation in plain words ------------------------------------------
def test_market_rationale_reads_in_plain_words_from_the_real_format():
    from forge.db.models import Licence
    from forge.scoring import ScoringInputs, _scaling, _market_pull, describe_market_pull
    from forge.config import load_scoring_config
    from forge.streams.base import EvidenceRecord, SourceSpec, StreamResult, SubSignal

    syn = EvidenceRecord("S1_funding", 1.0, "x", SourceSpec("mock:funding", Licence.synthetic, "m"))
    results = [StreamResult("S3_roadmaps", [SubSignal("industrial_regulatory_pull", 2, "d")]),
               StreamResult("S1_funding", [SubSignal("funding_momentum", 4e6, "d", [syn])]),
               StreamResult("S5_procurement", [SubSignal("public_procurement_notices", 7, "d")]),
               StreamResult("S2_patents", [SubSignal("filing_trend_slope", 1.5, "d")])]
    rationale = _market_pull(ScoringInputs(NS(), results), _scaling(load_scoring_config("config/scoring.yaml"))).rationale
    said = describe_market_pull(rationale)
    assert said == ("2 roadmap or standard matches; €4.0M private funding in the space (synthetic demo data); "
                    "7 public tenders; patent filings rising")
    assert "=" not in said and "n/a" not in said
    assert describe_market_pull("pull=n/a, funding=n/a, eu_public=n/a, public_tenders=n/a, slope=n/a, "
                                "eu_aligned=False") == "no market signal found"
    assert describe_market_pull("pull=1, eu_public=€3.0M, slope=-2.0, eu_aligned=True") == \
        "1 roadmap or standard match; €3.0M EU research funding; patent filings falling; in an EU priority area"


def test_every_recommendation_has_a_plain_headline_and_no_record_pointers():
    strong = _p(_inp(facts=FIELD, opps=[SOURCED_MEETS], fits=[FIT], screening=SCREEN_OK, companies=STRONG_COMPANIES,
                     residual=(14.0, "asset.key_dates.filing_date=2020-01-01"),
                     market=(0.7, "pull=1, funding=n/a, eu_public=n/a, public_tenders=n/a, slope=n/a, eu_aligned=True")))
    assert strong.headline.startswith("Strong on what is known") and len(strong.strong) == 2
    unknown = _p(_inp())
    assert unknown.headline.startswith("Too little is known to rank it")
    release = _p(_inp(residual=(1.0, "asset.key_dates.filing_date=2007-01-01"), screening=SCREEN_OK))
    assert release.headline == "Little protection left (~1.0 years) and no company has confirmed a need."
    for p in (strong, unknown, release):
        for f in p.factors:
            assert "←" not in f.says and "market_pull dimension" not in f.says
    assert strong.factor("market_signals").says == "1 roadmap or standard match; in an EU priority area"
    assert "market_pull dimension ←" in strong.factor("market_signals").basis  # the pointer stays on record
    assert strong.factor("companies").says == ("3 companies: 1 confirmed a need, 2 already known to the university")
    assert strong.factor("residual_life").says == "~14.0 years of protection left"
    assert unknown.decisive["anchor"] in ("opportunities", "dossier", "step", "facts", "why", "companies", "grounding")
