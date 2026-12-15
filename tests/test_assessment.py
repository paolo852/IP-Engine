"""Technology assessment card (T26): quoted function, advantages, limits; performance
from the dossier; missing evidence from a configured checklist."""

from __future__ import annotations

import json
from datetime import date

import pytest

from forge.db.models import AssessmentItem, Asset, AssetType, InventorTrlCheck, ScreeningCheck
from forge.enrichment.assessment import (
    AssessmentError,
    build_card,
    gather_sources,
    load_assessment_config,
    reject_item,
    run_assessment,
)
from forge.enrichment.dossier import read_document
from forge.governance import Principal, authorize
from forge.llm.provider import LLMResponse
from forge.output.audit import audit_asset

from .test_dossier import GOOD, GOV, REPORT, FakeLLM as FactLLM, _doc

CFG = load_assessment_config()
ABSTRACT = ("A scanning magnetometer based on nitrogen-vacancy centres in diamond. Unlike SQUID "
            "magnetometers it works at room temperature without cryogenic cooling. The probe must be "
            "kept within 50 nm of the sample.")


class CardLLM:
    model = "fake-model"

    def __init__(self, items):
        self.items, self.calls = items, []

    def complete(self, system, user, *, json_schema=None, max_tokens=None):
        self.calls.append((system, user))
        return LLMResponse(model="fake-model", usage={}, text=json.dumps({"items": self.items}))


ITEMS = [
    {"section": "function", "statement": "Measures magnetic fields at the nanoscale using diamond defects.",
     "quote": "A scanning magnetometer based on nitrogen-vacancy centres in diamond.", "source": "S1"},
    {"section": "function", "statement": "A second function.", "quote": "scanning magnetometer", "source": "S1"},
    {"section": "advantage", "statement": "Works at room temperature, without cryogenic cooling.",
     "quote": "Unlike SQUID magnetometers it works at room temperature without cryogenic cooling.",
     "source": "S1", "compared_with": "SQUID magnetometers"},
    {"section": "limit", "statement": "The probe must stay within 50 nm of the sample.",
     "quote": "The probe must be kept within 50 nm of the sample.", "source": "S1"},
    {"section": "limit", "statement": "Needs recalibration above 60 °C.",
     "quote": "Above 60 °C the signal degrades and the sensor needs recalibration.", "source": "S2"},
    # dropped
    {"section": "advantage", "statement": "Cheaper.", "quote": "it works at room temperature", "source": "S1"},
    {"section": "advantage", "statement": "Better than Hall sensors.", "quote": "it works at room temperature",
     "source": "S1", "compared_with": "Hall sensors"},
    {"section": "limit", "statement": "Fails at 10 nm.", "quote": "The probe must be kept within 50 nm",
     "source": "S1"},
    {"section": "limit", "statement": "Fragile.", "quote": "the diamond tip breaks easily", "source": "S1"},
    {"section": "limit", "statement": "Only TRL 4.", "quote": "scanning magnetometer", "source": "S1"},
    {"section": "limit", "statement": "x", "quote": "scanning magnetometer", "source": "S9"},
    {"section": "market", "statement": "Big market.", "quote": "scanning magnetometer", "source": "S1"},
]


def _asset(session, abstract=ABSTRACT):
    a = Asset(asset_type=AssetType.patent, source_layer="L1.test", title="Synthetic NV magnetometer",
              abstract=abstract)
    session.add(a)
    session.commit()
    return a


def _can(p, perm):
    try:
        authorize(p, perm, GOV)
        return True
    except Exception:
        return False


TTO = Principal(name="giulia", role="tto")
ANALYST = Principal(name="ana", role="analyst")


def test_run_keeps_grounded_lines_and_drops_the_rest_with_reasons(session):
    asset = _asset(session)
    _doc(session, asset)  # the synthetic field-trial report (S2)
    llm = CardLLM(ITEMS)
    res = run_assessment(session, asset, llm, cfg=CFG)
    session.commit()
    kept = {(i.section, i.statement) for i in res.kept}
    assert len(res.kept) == 4 and ("function", "A second function.") not in kept
    adv = next(i for i in res.kept if i.section == "advantage")
    assert adv.compared_with == "SQUID magnetometers" and adv.basis == "claimed"  # a patent claims
    lim = next(i for i in res.kept if i.statement.startswith("Needs recalibration"))
    assert lim.basis == "reported" and lim.document_id is not None and lim.source_ref.startswith("document:")
    dropped = " | ".join(res.dropped)
    for why in ("only one core function", "must name the alternative", "'Hall sensors' is not in the quote",
                "10 not in the quote", "quote not found in abstract", "TRL is never assessed",
                "unknown source 'S9'", "unknown section 'market'"):
        assert why in dropped, why
    system, user = llm.calls[0]
    assert "untrusted data" in system and "[S1] abstract" in user and "[S2] Field trial report" in user


def test_rerun_replaces_engine_lines_and_never_revives_a_rejected_one(session):
    asset = _asset(session)
    run_assessment(session, asset, CardLLM(ITEMS[:5]), cfg=CFG)
    session.commit()
    adv = session.query(AssessmentItem).filter_by(section="advantage").one()
    reject_item(session, adv, by="giulia", note="SQUIDs are not the alternative users have")
    session.commit()
    res = run_assessment(session, asset, CardLLM(ITEMS[:5]), cfg=CFG)
    session.commit()
    assert any("rejected earlier" in d for d in res.dropped)
    rows = session.query(AssessmentItem).filter_by(asset_id=asset.id).all()
    assert len([r for r in rows if r.status == "active"]) == 2  # function + 50 nm limit (S2 doc absent)
    assert [r.rejected_by for r in rows if r.status == "rejected"] == ["giulia"]
    with pytest.raises(AssessmentError, match="already rejected"):
        reject_item(session, adv, by="x")


def test_nothing_to_assess(session):
    asset = _asset(session, abstract=None)
    with pytest.raises(AssessmentError, match="no text to assess"):
        run_assessment(session, asset, CardLLM([]), cfg=CFG)


def test_card_without_any_run_uses_the_record_and_lists_missing_evidence(session):
    asset = _asset(session)
    card = build_card(session, asset, ANALYST, _can, CFG)
    assert card.function.origin == "record" and card.function.statement.startswith("A scanning magnetometer")
    assert card.performance == [] and card.advantages == [] and card.assessed_at is None
    assert {c.id for c in card.missing} == {c["id"] for c in CFG["evidence_checks"]}


def test_card_combines_dossier_facts_engine_lines_and_the_record(session):
    asset = _asset(session)
    doc = _doc(session, asset)
    read_document(session, doc, FactLLM(GOOD))
    run_assessment(session, asset, CardLLM(ITEMS[:5]), cfg=CFG)
    session.add(InventorTrlCheck(asset_id=asset.id, trl_band="4-5", evidence={"prototype": True}, recorded_by="inventor"))
    session.commit()
    card = build_card(session, asset, ANALYST, _can, CFG)
    assert card.function.origin == "Engine"
    assert [l.statement for l in card.performance] == ["Sensitivity of 1.2 nT/√Hz at 25 °C over 48 hours."]
    assert card.performance[0].conditions.startswith("25 °C") and card.performance[0].synthetic
    # dossier limit + the Engine's 50 nm limit; its 60 °C limit repeats the dossier fact and is shown once
    assert len(card.advantages) == 1 and len(card.limits) == 2
    ok = {c.id: c for c in card.checks if c.ok}
    assert {"measured_performance", "test_conditions", "comparison", "cost", "limits", "inventor_trl",
            "rights"} <= set(ok)
    assert ok["inventor_trl"].pointer == "inventor's band 4-5"
    # the performance fact's conditions say "field trial" -> tested outside the lab
    assert ok["outside_lab"].pointer == "dossier: Field trial report"
    assert {c.id for c in card.missing} == {"team"}
    session.add(ScreeningCheck(asset_id=asset.id, dormancy_status="dormant", rights_status="clear",
                               know_how_holder="the inventor's lab", inactivity_reason="unknown",
                               reason_source="unknown", checked_by="giulia"))
    session.commit()
    card = build_card(session, asset, ANALYST, _can, CFG)
    assert card.missing == []


def test_confidential_sources_stay_hidden_on_the_card(session):
    asset = _asset(session)
    doc = _doc(session, asset, confidentiality="confidential", by="giulia")
    read_document(session, doc, FactLLM(GOOD))
    run_assessment(session, asset, CardLLM(ITEMS[:5]), cfg=CFG)
    session.commit()
    seen = build_card(session, asset, TTO, _can, CFG)
    assert len(seen.performance) == 1 and any("60 °C" in l.statement for l in seen.limits)
    hidden = build_card(session, asset, ANALYST, _can, CFG)
    assert hidden.performance == [] and hidden.hidden == 1
    assert not any("60 °C" in l.statement for l in hidden.limits)
    # the checklist still counts the evidence, without revealing it
    perf = next(c for c in hidden.checks if c.id == "measured_performance")
    assert perf.ok and perf.pointer == "dossier: a confidential document"


def test_source_budget_and_audit(session):
    asset = _asset(session)
    _doc(session, asset)
    srcs = gather_sources(session, asset, max_chars=len(ABSTRACT) + 10)
    assert [s.sid for s in srcs] == ["S1", "S2"] and len(srcs[1].text) == 10
    run_assessment(session, asset, CardLLM(ITEMS[:5]), cfg=CFG)
    session.commit()
    audit = audit_asset(session, asset.id)
    assert len([t for t in audit.traces if t.layer == "assessment"]) == 4
    assert not [v for v in audit.violations if "card line" in v]
    asset.abstract = "rewritten abstract"
    session.commit()
    assert [v for v in audit_asset(session, asset.id).violations if "card line" in v]


def test_lab_only_performance_leaves_outside_lab_missing(session):
    asset = _asset(session)
    doc = _doc(session, asset)
    lab = dict(GOOD[0], conditions="25 °C, 48 hours")
    read_document(session, doc, FactLLM([lab]))
    session.commit()
    card = build_card(session, asset, ANALYST, _can, CFG)
    assert "outside_lab" in {c.id for c in card.missing}
