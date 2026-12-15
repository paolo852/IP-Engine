"""Dormancy diagnosis on ten causes (T29)."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace as NS

import pytest

from forge.causes import CauseInputs, causes_for, diagnose_causes, load_causes_config
from forge.config import load_diagnosis_config
from forge.db.models import Company, DiagnosisSnapshot, NeedOutcome, NeedValidation, Track
from forge.diagnosis import BarrierFinding, Diagnosis, Finding
from forge.diagnosis_validation import snapshot_diagnosis
from forge.enrichment.dossier import read_document
from forge.workflow import record_screening

from .test_dossier import GOOD, FakeLLM, _asset, _doc

CFG = load_causes_config("config/causes.yaml")


def _diag(**statuses):
    return Diagnosis(asset_id=None, title="t", as_of=date(2026, 1, 1), findings=[
        BarrierFinding(barrier=b, label=b.replace("_", " ").capitalize(), status=Finding(s), detail=f"{b} detail",
                       evidence=[f"evidence:{b}"]) for b, s in statuses.items()])


def _by(cd):
    return {c.cause: c for c in cd.causes}


def _fact(ftype, statement="s", quote="q", by="engine", **details):
    return NS(fact_type=ftype, statement=statement, quote=quote, details=details, created_by=by, status="active")


def test_config_has_ten_causes_each_with_a_check():
    assert len(CFG["causes"]) == 10 and "information_gap" in CFG["causes"]
    assert all(spec["check"] for spec in CFG["causes"].values())


@pytest.mark.parametrize("bad", [{"causes": {"a": {"nature": "x", "check": "c"}}},
                                 {"causes": {f"c{i}": {"nature": "surmountable", "check": "c"} for i in range(10)}}])
def test_config_errors_are_caught(tmp_path, bad):
    import yaml

    p = tmp_path / "causes.yaml"
    p.write_text(yaml.safe_dump(bad))
    with pytest.raises(ValueError):
        load_causes_config(p)


def test_nothing_known_means_unknown_everywhere_and_an_information_gap():
    cd = diagnose_causes(CauseInputs(diagnosis=_diag()), CFG)
    by = _by(cd)
    assert all(by[c].status == "unknown" and by[c].confidence == "none" for c in by if c != "information_gap")
    assert cd.unknown_count == 9 and by["information_gap"].status == "indicated"
    assert not cd.leading  # the information gap is never a "leading cause"
    assert "First:" in by["information_gap"].check  # it says what to ask first


def test_barriers_feed_their_cause_with_their_evidence():
    cd = diagnose_causes(CauseInputs(diagnosis=_diag(residual_life="indicated", low_maturity="clear",
                                                     weak_market_pull="indicated", no_validated_demand="unknown")),
                         CFG)
    by = _by(cd)
    assert by["timing"].status == "indicated" and by["timing"].nature == "structural"
    assert "evidence:residual_life" in by["timing"].evidence_for[0].text  # the pointer travels (rule 1)
    assert by["technical"].status == "not_indicated" and by["technical"].confidence == "medium"
    assert by["market"].status == "indicated" and by["market"].confidence == "medium"


def test_capital_intensity_makes_economic_structural_only_when_indicated():
    assert _by(diagnose_causes(CauseInputs(diagnosis=_diag(capital_intensity="indicated")), CFG))[
        "economic"].nature == "structural"
    assert _by(diagnose_causes(CauseInputs(diagnosis=_diag(capital_intensity="clear")), CFG))[
        "economic"].nature == "surmountable"


def test_for_and_against_make_a_contested_cause_with_low_confidence():
    facts = [(_fact("limit", "Degrades above 60 °C", "Above 60 °C the signal degrades"), "Report"),
             (_fact("performance", "1.2 nT", "1.2 nT", conditions="field trial"), "Report")]
    tech = _by(diagnose_causes(CauseInputs(diagnosis=_diag(), facts=facts), CFG))["technical"]
    assert tech.status == "contested" and tech.confidence == "low"
    assert "Above 60 °C" in tech.evidence_for[0].text and "Tested outside the lab" in tech.evidence_against[0].text


def test_lab_only_performance_is_not_evidence_against_technical():
    facts = [(_fact("performance", "1.2 nT in the lab", "1.2 nT", conditions="25 °C"), "Report")]
    assert _by(diagnose_causes(CauseInputs(diagnosis=_diag(), facts=facts), CFG))["technical"].status == "unknown"


def test_the_tto_statement_weighs_more_and_maps_barrier_ids_to_causes():
    screening = NS(inactivity_reason="fragmented_ownership", rights_status="co_ownership_unresolved",
                   know_how_holder="Prof. Invented", checked_by="giulia")
    by = _by(diagnose_causes(CauseInputs(diagnosis=_diag(), screening=screening), CFG))
    assert by["ip"].status == "indicated" and by["ip"].confidence == "high" and by["ip"].person_stated
    assert {i.by for i in by["ip"].evidence_for} == {"giulia"}
    assert by["team"].status == "not_indicated" and "Prof. Invented" in by["team"].evidence_against[0].text
    # a cause id is accepted directly; unknown / other say nothing
    s2 = NS(inactivity_reason="visibility", rights_status="unknown", know_how_holder=None, checked_by="giulia")
    assert _by(diagnose_causes(CauseInputs(diagnosis=_diag(), screening=s2), CFG))["visibility"].status == "indicated"
    s3 = NS(inactivity_reason="unknown", rights_status="unknown", know_how_holder=None, checked_by="giulia")
    assert all(c.status == "unknown" for c in diagnose_causes(CauseInputs(diagnosis=_diag(), screening=s3), CFG).causes
               if c.cause != "information_gap")


def test_absence_of_records_is_not_evidence_for_visibility_or_resources():
    by = _by(diagnose_causes(CauseInputs(diagnosis=_diag(weak_market_pull="indicated")), CFG))
    assert by["visibility"].status == "unknown" and by["resources"].status == "unknown"
    events = [(_fact("history_event", "Contacted X", "X was contacted", event_type="company_contacted"), "Log"),
              (_fact("history_event", "Got a grant", "grant", event_type="funding"), "Log")]
    by = _by(diagnose_causes(CauseInputs(diagnosis=_diag(), facts=events), CFG))
    assert by["visibility"].status == "not_indicated" and by["resources"].status == "not_indicated"


def test_application_and_gap_use_only_sourced_requirements():
    rejected = NS(application="Battery QC", status="rejected", rejected_note="cells are too small", rejected_by="ana",
                  requirement=None)
    assumed = NS(application="Blade inspection", status="active", rejected_note=None, rejected_by=None,
                 requirement={"status": "assumed", "by": "engine"})
    gap_short = {"status": "short", "text": "Short by 0.2 nT/√Hz"}
    by = _by(diagnose_causes(CauseInputs(diagnosis=_diag(), opportunities=[(rejected, {}), (assumed, gap_short)],
                                         has_applications=True), CFG))
    assert by["application"].status == "indicated" and "cells are too small" in by["application"].evidence_for[0].text
    assert any("assumptions only" in i.text for i in by["application"].context)
    # an assumed requirement's gap is context, never evidence
    assert by["technical"].status == "unknown" and "Short by" in by["technical"].context[0].text
    sourced = NS(application="Blade inspection", status="active", rejected_note=None, rejected_by=None,
                 requirement={"status": "sourced", "by": "ana"})
    by = _by(diagnose_causes(CauseInputs(diagnosis=_diag(), opportunities=[(sourced, gap_short)]), CFG))
    assert by["technical"].status == "indicated" and by["technical"].evidence_for[0].by == "ana"


def test_hidden_documents_are_counted_but_not_quoted():
    facts = [(_fact("limit", "Secret limit", "secret quote"), None)]
    tech = _by(diagnose_causes(CauseInputs(diagnosis=_diag(), facts=facts), CFG))["technical"]
    assert tech.status == "indicated" and "secret" not in tech.evidence_for[0].text
    assert "confidential document" in tech.evidence_for[0].text


def _setup(session):
    from forge.config import load_dormancy_config, load_trl_config

    asset = _asset(session)
    doc = _doc(session, asset)
    read_document(session, doc, FakeLLM(GOOD))
    session.commit()
    cfgs = dict(cfg=load_diagnosis_config("config/diagnosis.yaml"), trl_cfg=load_trl_config("config/trl.yaml"),
                dormancy_cfg=load_dormancy_config("config/dormancy.yaml"))
    return asset, doc, cfgs


def test_end_to_end_from_the_store_and_frozen_in_the_snapshot(session):
    from forge.diagnosis import diagnose_asset

    asset, doc, cfgs = _setup(session)
    record_screening(session, asset, dormancy_status="stalled", rights_status="co_ownership_unresolved",
                     know_how_holder="Prof. Invented", inactivity_reason="ip", reason_source="corrected",
                     checked_by="giulia")
    co = Company(name="Invented Wind Services GmbH", normalized_name="invented wind services")
    session.add(co)
    session.flush()
    session.add(NeedValidation(asset_id=asset.id, company_id=co.id, track=Track.customer,
                               outcome=NeedOutcome.need_confirmed, validated_by="ana", company_confirmed=True,
                               interview_date=date(2024, 2, 1)))
    session.commit()
    by = _by(causes_for(session, asset, diagnose_asset(session, asset, **cfgs), CFG))
    assert by["ip"].status == "indicated" and by["ip"].confidence == "high"
    assert any("co-owned" in i.text for i in by["ip"].context)  # the rights fact, quoted
    assert by["technical"].status == "contested"  # a limit for, a field trial against
    assert by["visibility"].status == "not_indicated"  # the contact event + the interview
    assert any("Invented Wind Services" in i.text and i.by == "ana" for i in by["market"].evidence_against)
    assert any("EUR 4,500" in i.text for i in by["economic"].context)
    # hidden for someone who may not see the document
    hidden = _by(causes_for(session, asset, diagnose_asset(session, asset, **cfgs), CFG, may_see=lambda d: False))
    assert "Above 60" not in " ".join(i.text for i in hidden["technical"].evidence_for)
    snap = snapshot_diagnosis(session, asset, trigger="manual", causes_cfg=CFG, **cfgs)
    session.commit()
    stored = session.get(DiagnosisSnapshot, snap.id).findings
    assert stored["cause:ip"] == "indicated" and "residual_life" in stored
