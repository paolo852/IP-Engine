"""Opportunities with the requirement gap (T27)."""

from __future__ import annotations

import json

import pytest

from forge.db.models import AssetProfile, Licence, NeedValidation, Opportunity, Source
from forge.enrichment.dossier import read_document
from forge.enrichment.opportunity import (
    OpportunityError,
    opportunities_view,
    reject_opportunity,
    requirement_gap,
    run_opportunities,
    set_requirement,
)
from forge.llm.provider import LLMResponse
from forge.output.audit import audit_asset

from .test_assessment import ANALYST, TTO, _asset, _can
from .test_dossier import GOOD, FakeLLM as FactLLM, _doc

APPS = [
    {"application": "Wind-turbine blade inspection", "end_customer": "wind-farm operators",
     "use_case": "find hidden defects in blades"},
    {"application": "Battery cell quality control", "end_customer": "cell makers", "use_case": "screen cells"},
]
ROADMAP = "data/s3_corpus.jsonl"


class OppLLM:
    model = "fake-model"

    def __init__(self, items):
        self.items, self.calls = items, []

    def complete(self, system, user, *, json_schema=None, max_tokens=None):
        self.calls.append((system, user))
        return LLMResponse(model="fake-model", usage={}, text=json.dumps({"opportunities": self.items}))


BLADE = {
    "app": "A1",
    "industrial_process": {"value": "Periodic inspection of wind-turbine blades.",
                           "quote": "tested on a wind-turbine blade at the Synthetic Test Site", "source": "S2"},
    "problem": {"value": "Defects under the surface are missed."},  # no source -> assumed
    "current_solution": {"value": "Ultrasound inspection by rope teams.", "quote": "rope access ultrasound",
                         "source": "S2"},  # quote not in the source -> assumed
    "value": {"value": "Saves 30% of inspection time.", "quote": "In June 2023 Invented Wind Services GmbH",
              "source": "S2"},  # number not in the quote -> assumed
    "requirement": {"metric": "sensitivity", "threshold": "1", "unit": "nT/√Hz", "direction": "at_most",
                    "statement": "Sensitivity of at most 1 nT/√Hz is needed."},
    "inventors_use": {"quote": "the prototype magnetometer was tested on a wind-turbine blade", "source": "S2"},
}
BATTERY = {
    "app": "A2",
    "problem": {"value": "Faulty cells reach the pack.", "quote": "Unlike SQUID magnetometers", "source": "S1"},
    "requirement": {"metric": "sensitivity", "threshold": "5", "unit": "nT/√Hz", "direction": "at_most",
                    "statement": "Sensitivity of 5 nT/√Hz is enough.", "quote": "", "source": ""},
    "inventors_use": {"quote": "rope access", "source": "S2"},
}


def _profile(session, asset, apps=APPS):
    src = Source(source_type="llm_enrichment", licence=Licence.internal, locator="test")
    session.add(AssetProfile(asset_id=asset.id, source=src, problem="p", solution="s", applications=[],
                             query_terms=[], candidate_applications=apps, model="test", prompt_version="t"))
    session.commit()


def _ready(session):
    asset = _asset(session)
    doc = _doc(session, asset)
    read_document(session, doc, FactLLM(GOOD))
    _profile(session, asset)
    return asset, doc


def test_run_sources_what_it_can_and_labels_the_rest_as_assumptions(session):
    asset, _ = _ready(session)
    llm = OppLLM([BLADE, BATTERY, {"app": "A9"}, dict(BLADE)])
    res = run_opportunities(session, asset, llm, corpus_path=ROADMAP)
    session.commit()
    assert len(res.kept) == 2
    blade = next(o for o in res.kept if o.application.startswith("Wind"))
    f = blade.fields
    assert f["industrial_process"]["status"] == "sourced" and f["industrial_process"]["by"] == "engine"
    assert f["problem"]["status"] == "assumed" and f["problem"]["note"] == "no source states it"
    assert f["current_solution"]["status"] == "assumed" and "quote not found" in f["current_solution"]["note"]
    assert f["value"]["status"] == "assumed" and "30 not in the quote" in f["value"]["note"]
    assert blade.requirement["status"] == "assumed" and blade.requirement["threshold"] == 1.0
    assert blade.inventors_use["source_label"] == "Field trial report"
    battery = next(o for o in res.kept if o.application.startswith("Battery"))
    assert battery.inventors_use is None  # quote not in the source: proposed beyond the inventors'
    # a real quote that does not speak of the item is no source
    assert battery.fields["problem"]["status"] == "assumed"
    assert battery.fields["problem"]["note"] == "the quote does not speak of it"
    assert blade.requirement["statement"] == "Sensitivity of at most 1 nT/√Hz is needed."
    assert any("unknown or repeated" in n for n in res.notes)
    system, user = llm.calls[0]
    assert "[A1] Wind-turbine blade inspection" in user and "untrusted data" in system and "TRL" in system


def test_gap_against_demonstrated_performance(session):
    asset, doc = _ready(session)
    run_opportunities(session, asset, OppLLM([BLADE, BATTERY]))
    session.commit()
    view = opportunities_view(session, asset, ANALYST, _can)
    gaps = {o["row"].application: o["gap"] for o in view["rows"]}
    blade = gaps["Wind-turbine blade inspection"]
    assert blade["status"] == "short" and "Short by 0.2" in blade["text"] and "ASSUMED" in blade["text"]
    assert blade["statement"].startswith("Sensitivity of 1.2")
    assert gaps["Battery cell quality control"]["status"] == "meets"


@pytest.mark.parametrize("req, status", [
    ({"metric": "sensitivity", "threshold": 2, "unit": "nT/√Hz", "direction": "at_most"}, "meets"),
    ({"metric": "sensitivity", "threshold": 2, "unit": "pT", "direction": "at_most"}, "unit_mismatch"),
    ({"metric": "spatial resolution", "threshold": 50, "unit": "nm", "direction": "at_most"}, "no_data"),
    ({"metric": "sensitivity", "threshold": 1, "unit": "nT/√Hz", "direction": "at_least"}, "meets"),
    (None, "no_requirement"),
])
def test_gap_cases(session, req, status):
    asset, doc = _ready(session)
    assert requirement_gap(req, list(doc.facts))["status"] == status


def test_person_sets_the_requirement_and_a_redraft_keeps_it(session):
    asset, doc = _ready(session)
    run_opportunities(session, asset, OppLLM([BLADE]))
    session.commit()
    opp = session.query(Opportunity).one()
    with pytest.raises(OpportunityError, match="not in the quote"):
        set_requirement(session, opp, metric="sensitivity", threshold="0.5", unit="nT/√Hz", direction="at_most",
                        statement="Needs 0.5 nT/√Hz.", by="ana", document=doc,
                        quote="It reached a sensitivity of 1.2 nT/√Hz")
    with pytest.raises(OpportunityError, match="number"):
        set_requirement(session, opp, metric="x", threshold="low", unit="", direction="at_most",
                        statement="Low.", by="ana")
    req = set_requirement(session, opp, metric="sensitivity", threshold="1.5", unit="nT/√Hz",
                          direction="at_most", statement="Operators need at most 1.5 nT/√Hz.", by="ana",
                          interview="Invented Wind Services, call of 3 Dec")
    session.commit()
    assert req["status"] == "sourced" and req["source_ref"] == "interview" and req["by"] == "ana"
    run_opportunities(session, asset, OppLLM([BLADE]))
    session.commit()
    session.refresh(opp)
    assert opp.requirement["by"] == "ana" and opp.requirement["threshold"] == 1.5
    view = opportunities_view(session, asset, ANALYST, _can)
    assert view["rows"][0]["gap"]["status"] == "meets"
    # no source at all -> saved, but as an assumption
    req = set_requirement(session, opp, metric="sensitivity", threshold="1", unit="nT/√Hz",
                          direction="at_most", statement="Probably 1 nT/√Hz.", by="ana")
    assert req["status"] == "assumed"


def test_rejected_application_is_not_redrafted(session):
    asset, _ = _ready(session)
    run_opportunities(session, asset, OppLLM([BLADE, BATTERY]))
    session.commit()
    opp = session.query(Opportunity).filter(Opportunity.application.like("Battery%")).one()
    with pytest.raises(OpportunityError, match="say why"):
        reject_opportunity(session, opp, by="giulia", note=" ")
    reject_opportunity(session, opp, by="giulia", note="cell makers screen with X-ray already")
    session.commit()
    res = run_opportunities(session, asset, OppLLM([BLADE, BATTERY]))
    assert any("rejected earlier" in n for n in res.notes) and len(res.kept) == 1
    view = opportunities_view(session, asset, ANALYST, _can)
    assert [o["row"].application for o in view["rejected"]] == ["Battery cell quality control"]


def test_no_applications_or_no_text(session):
    asset = _asset(session)
    with pytest.raises(OpportunityError, match="no candidate applications"):
        run_opportunities(session, asset, OppLLM([]))
    _profile(session, asset)
    asset.abstract = None
    session.commit()
    with pytest.raises(OpportunityError, match="no text"):
        run_opportunities(session, asset, OppLLM([]))


def test_confidential_sources_hidden_and_interview_requirements_listed(session):
    from forge.db.models import Company, Track

    asset = _asset(session)
    doc = _doc(session, asset, confidentiality="confidential", by="giulia")
    read_document(session, doc, FactLLM(GOOD))
    _profile(session, asset)
    run_opportunities(session, asset, OppLLM([BLADE]))
    c = Company(name="Invented Wind Services", normalized_name="invented wind services")
    session.add(c)
    session.flush()
    session.add(NeedValidation(asset_id=asset.id, company_id=c.id, track=Track.customer, outcome="need_confirmed",
                               validated_by="ana", company_confirmed=True,
                               performance_required="detect 2 mm delaminations"))
    session.commit()
    hidden = opportunities_view(session, asset, ANALYST, _can)["rows"][0]
    assert hidden["fields"]["industrial_process"]["quote"] == ""
    assert hidden["fields"]["industrial_process"]["source_label"] == "a confidential document"
    assert hidden["gap"]["status"] == "short" and hidden["gap"]["quote"] == ""
    assert hidden["inventors_use"]["quote"] == ""
    seen = opportunities_view(session, asset, TTO, _can)
    assert seen["rows"][0]["fields"]["industrial_process"]["quote"]
    assert [v.performance_required for v in seen["interview_requirements"]] == ["detect 2 mm delaminations"]


def test_audit_checks_sourced_items_and_assumption_labels(session):
    asset, _ = _ready(session)
    run_opportunities(session, asset, OppLLM([BLADE]))
    session.commit()
    audit = audit_asset(session, asset.id)
    assert [t for t in audit.traces if t.layer == "opportunity"]
    assert not [v for v in audit.violations if "opportunity" in v]
    opp = session.query(Opportunity).one()
    f = dict(opp.fields)
    f["industrial_process"] = dict(f["industrial_process"], quote="not in the report")
    f["problem"] = dict(f["problem"], status="fact")
    opp.fields = f
    session.commit()
    v = [x for x in audit_asset(session, asset.id).violations if "opportunity" in x]
    assert any("quote is not in" in x for x in v) and any("neither sourced nor labelled" in x for x in v)


def test_roadmaps_linked_by_s3_can_source_items_but_not_the_inventors_use(session):
    from forge.db.models import Evidence
    from forge.streams.s3_roadmaps import STREAM

    asset, _ = _ready(session)
    src = Source(source_type="s3_corpus", licence=Licence.public, locator="eu-photonics-roadmap")
    session.add(Evidence(asset_id=asset.id, source=src, stream=STREAM, snippet="roadmap",
                         link="https://example.org/photonics-roadmap"))
    session.commit()
    quote = "Photonic integrated circuits and optical interconnects are strategic for energy-efficient edge computing"
    item = {"app": "A1", "value": {"value": "Energy-efficient edge computing is a priority.", "quote": quote,
                                   "source": "S3"},
            "inventors_use": {"quote": quote, "source": "S3"}}
    llm = OppLLM([item])
    res = run_opportunities(session, asset, llm, corpus_path=ROADMAP)
    assert "[S3] European Photonics Roadmap" in llm.calls[0][1]
    opp = res.kept[0]
    assert opp.fields["value"]["status"] == "sourced"
    assert opp.fields["value"]["source_ref"] == "roadmap:eu-photonics-roadmap"
    assert opp.inventors_use is None
