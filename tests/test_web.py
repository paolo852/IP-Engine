"""Demo web UI: dashboard, asset detail (grounded), and RBAC-gated writes."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from forge.db.base import make_session_factory
from forge.repository import latest_decision, latest_outcome
from forge.seed import seed_demo
from forge.web import create_app

AS_OF = date(2026, 6, 18)


@pytest.fixture()
def client(engine):
    factory = make_session_factory(engine)
    app = create_app(session_factory=factory)
    return TestClient(app)


@pytest.fixture()
def seeded(session):
    seed_demo(session, as_of=AS_OF)
    return session


def test_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_dashboard_empty(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "No assets yet" in r.text


def test_dashboard_lists_ranked_assets(client, seeded):
    r = client.get("/")
    assert r.status_code == 200
    # The home is the pipeline board: every step, with the demo assets in it.
    assert "photonic interconnect" in r.text.lower()
    assert "Pipeline" in r.text and "4 · Decide" in r.text
    ranked = client.get("/assets").text  # the ranked table lives under "All assets"
    assert "All assets" in ranked and "photonic interconnect" in ranked.lower()


def test_asset_detail_shows_score_grounding_and_provenance(client, seeded):
    from forge.db.models import Asset

    asset = seeded.query(Asset).filter(Asset.title.like("Low-power photonic%")).one()
    r = client.get(f"/asset/{asset.id}")
    assert r.status_code == 200
    assert "See grounding" in r.text                # evidence lives in the appendix
    assert "Ventureability" in r.text
    assert "technology_maturity" in r.text          # dimension breakdown
    assert "asset.abstract" in r.text or "asset.claims_or_description" in r.text  # grounding
    assert "no source → no claim" in r.text         # provenance section
    assert "Dormancy rules" in r.text


def test_asset_detail_404_for_unknown(client):
    import uuid

    assert client.get(f"/asset/{uuid.uuid4()}").status_code == 404
    assert client.get("/asset/not-a-uuid").status_code == 404


def test_admin_can_record_decision(client, seeded, monkeypatch):
    from forge.db.models import Asset

    monkeypatch.setenv("FORGE_ROLE", "admin")
    asset = seeded.query(Asset).first()
    r = client.post(
        f"/asset/{asset.id}/decide",
        data={"decision": "sprint", "decided_by": "committee@org"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    seeded.expire_all()
    dec = latest_decision(seeded, asset.id)
    assert dec is not None and dec.decision.value == "sprint"
    # The decision snapshots the engine score that informed it.
    assert dec.engine_score is not None


def test_viewer_cannot_record_decision(client, seeded, monkeypatch):
    from forge.db.models import Asset

    from forge.db.models import CommitteeDecision

    monkeypatch.setenv("FORGE_ROLE", "viewer")
    asset = seeded.query(Asset).first()
    before = seeded.query(CommitteeDecision).count()
    r = client.post(
        f"/asset/{asset.id}/decide",
        data={"decision": "sprint"},
        follow_redirects=False,
    )
    assert r.status_code == 403
    seeded.expire_all()
    assert seeded.query(CommitteeDecision).count() == before  # nothing recorded


def test_committee_can_record_outcome(client, seeded, monkeypatch):
    from forge.db.models import Asset

    monkeypatch.setenv("FORGE_ROLE", "committee")
    asset = seeded.query(Asset).first()
    r = client.post(
        f"/asset/{asset.id}/outcome",
        data={"outcome": "licensed", "recorded_by": "ops@org"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    seeded.expire_all()
    out = latest_outcome(seeded, asset.id)
    assert out is not None and out.outcome.value == "licensed"


def test_viewer_detail_hides_decision_form(client, seeded, monkeypatch):
    from forge.db.models import Asset

    monkeypatch.setenv("FORGE_ROLE", "viewer")
    asset = seeded.query(Asset).filter(Asset.title.like("Solid-state%")).one()  # at Step 4
    r = client.get(f"/asset/{asset.id}")
    assert r.status_code == 200
    assert "may not record this step" in r.text
    assert "Record committee decision" not in r.text


_PATENT_FORM = {
    "title": "Solid-state lithium battery with sulfide electrolyte",
    "source_locator": "https://patents.google.com/patent/EP3000000A1",
    "licence": "public",
    "asset_type": "patent",
    "abstract": "A solid-state lithium battery reduces dendrite formation at high "
                "current density. The cell improves cycle life for grid storage.",
    "claims_or_description": "A battery cell comprising a sulfide glass electrolyte "
                            "and a lithium-stabilising additive between cathode and anode.",
    "legal_status": "granted",
    "fee_status": "active",
    "priority_date": "2014-09-10",
    "filing_date": "2015-09-01",
    "grant_date": "2018-11-12",
    "inventors": "M. Rossi, L. Bianchi",
    "owners": "Example Research Institute",
}


def test_add_patent_profiles_scores_and_grounds(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    r = client.post("/new", data=_PATENT_FORM, follow_redirects=False)
    assert r.status_code == 303
    location = r.headers["location"]
    assert location.startswith("/asset/")

    # The detail page (a fresh session) shows a persisted score with breakdown and
    # grounded provenance — proving the whole add → profile → score path committed.
    detail = client.get(location).text
    assert "Ventureability" in detail
    assert "technology_maturity" in detail            # score breakdown persisted
    assert "patents.google.com/patent/EP3000000A1" in detail  # provenance source
    assert "no source → no claim" in detail


def test_add_asset_appears_on_dashboard(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    client.post("/new", data=_PATENT_FORM, follow_redirects=False)
    home = client.get("/").text
    assert "Solid-state lithium battery" in home


def test_viewer_cannot_add_asset(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    assert client.get("/new").status_code == 403
    assert client.post("/new", data=_PATENT_FORM,
                       follow_redirects=False).status_code == 403


def test_add_asset_rejects_restricted_licence(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    bad = {**_PATENT_FORM, "licence": "licensed_dealroom"}
    r = client.post("/new", data=bad, follow_redirects=False)
    # Governance (rule 4) bounces it back to the form with an error, nothing stored.
    assert r.status_code == 303 and r.headers["location"].startswith("/new/form?error=")
    assert "Solid-state lithium battery" not in client.get("/").text


_PATENT_DOC = (
    "United States Patent\n"
    "(54) Title of Invention: Solid-state lithium battery with sulfide electrolyte\n"
    "(57) Abstract\n"
    "A solid-state lithium battery reduces dendrite formation at high current density.\n\n"
    "What is claimed is:\n"
    "1. A battery cell comprising a sulfide glass electrolyte and a lithium additive.\n"
).encode("utf-8")

_RESULT_DOC = (
    "Deliverable D3.2 — Work Package 3\n"
    "A scalable enzymatic process for depolymerising mixed plastic waste\n\n"
    "Abstract\n"
    "This paper presents an enzymatic process for depolymerising plastic waste.\n\n"
    "References\n[1] doi:10.1000/example.2021\n"
).encode("utf-8")


def _review_and_save(client, name, doc, *, change=None):
    """Upload -> review page -> save with the fields as read (optionally changed)."""
    import html as _html
    import re as _re

    page = client.post("/upload", files={"file": (name, doc, "text/plain")}, data={"licence": "public"})
    assert page.status_code == 200 and "Save and analyse" in page.text
    form = {}
    for m in _re.finditer(r'<input type="(?:hidden|text|date)"[^>]*name="([^"]+)"[^>]*value="([^"]*)"', page.text):
        form[m.group(1)] = _html.unescape(m.group(2))
    for m in _re.finditer(r'<textarea[^>]*name="([^"]+)"[^>]*>(.*?)</textarea>', page.text, _re.S):
        form[m.group(1)] = _html.unescape(m.group(2))
    sel = _re.search(r'name="asset_type">.*?<option value="([^"]+)" selected', page.text, _re.S)
    form["asset_type"] = sel.group(1)
    form["licence"] = "public"
    form.update(change or {})
    return page, client.post("/upload/save", data=form, follow_redirects=False)


def test_upload_patent_classifies_and_scores(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    _, r = _review_and_save(client, "patent.txt", _PATENT_DOC)
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("/asset/")
    detail = client.get(loc).text
    assert "patent" in detail.lower()
    assert "Ventureability" in detail
    assert "Classified as patent" in detail            # explainable classification note


def test_upload_result_classified_as_unpatented(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    _, r = _review_and_save(client, "deliverable.txt", _RESULT_DOC)
    assert r.status_code == 303
    detail = client.get(r.headers["location"]).text
    assert "project result" in detail            # asset type from classification
    assert "Classified as unpatented result" in detail


def test_upload_unreadable_document_bounces(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    r = client.post(
        "/upload",
        files={"file": ("empty.txt", b"   ", "text/plain")},
        data={"licence": "public"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/upload?error=")


def test_viewer_cannot_upload(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    assert client.get("/upload").status_code == 403
    r = client.post(
        "/upload",
        files={"file": ("patent.txt", _PATENT_DOC, "text/plain")},
        data={"licence": "public"},
        follow_redirects=False,
    )
    assert r.status_code == 403


def test_ingest_epo_form_renders(client, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    monkeypatch.delenv("FORGE_EPO_OPS_KEY", raising=False)
    r = client.get("/ingest-epo")
    assert r.status_code == 200
    assert "Ingest a patent from EPO" in r.text
    assert "not configured" in r.text  # no key -> the warning shows


def test_ingest_epo_without_key_reports_error(client, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    monkeypatch.delenv("FORGE_EPO_OPS_KEY", raising=False)
    r = client.post("/ingest-epo", data={"refs": "EP1000000"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/ingest-epo?error=")
    assert "FORGE_EPO_OPS_KEY" in r.headers["location"]


def test_ingest_epo_empty_input_reports_error(client, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    r = client.post("/ingest-epo", data={"refs": "   "}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/ingest-epo?error=")


def test_viewer_cannot_ingest_epo(client, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    assert client.get("/ingest-epo").status_code == 403
    assert client.post(
        "/ingest-epo", data={"refs": "EP1000000"}, follow_redirects=False
    ).status_code == 403


def _ventureability(value, coverage):
    from forge.scoring import DimensionScore, VentureabilityScore

    dims = [DimensionScore("technology_maturity", value, "rationale")]
    return VentureabilityScore(value, coverage, dims, {"technology_maturity": 1.0})


def test_low_coverage_asset_flagged_for_human_review(client, session):
    from forge.repository import save_asset, save_score

    from .synthetic.assets import synthetic_patent_bundle

    asset = save_asset(session, synthetic_patent_bundle())
    save_score(session, asset, _ventureability(0.6, 0.2), routing="watch")  # below floor
    detail = client.get(f"/asset/{asset.id}").text
    assert "Insufficient market evidence" in detail
    assert "needs human review" in detail
    assert "provisional" in detail


def test_well_covered_asset_not_flagged(client, session):
    from forge.repository import save_asset, save_score

    from .synthetic.assets import synthetic_patent_bundle

    asset = save_asset(session, synthetic_patent_bundle())
    save_score(session, asset, _ventureability(0.7, 0.85), routing="sprint")  # above floor
    detail = client.get(f"/asset/{asset.id}").text
    assert "Insufficient market evidence" not in detail


def test_raw_profile_is_collapsed_search_basis(client, seeded):
    from forge.db.models import Asset

    asset = seeded.query(Asset).filter(Asset.title.like("Low-power photonic%")).one()
    detail = client.get(f"/asset/{asset.id}").text
    # The paraphrase is demoted to an expandable "search basis", not the headline.
    assert "Search basis" in detail
    assert '<details class="appendix">' in detail


def test_detail_shows_decision_view_when_synthesis_present(client, session):
    from forge.db.models import AssetSynthesis
    from forge.repository import save_asset, save_score, save_synthesis

    from .synthetic.assets import synthetic_patent_bundle

    class _Synth:
        recommendation = "License to an instrument maker"
        summary = "Three plausible measurement markets; capital-intensive."
        open_questions = ["Who pays for the resolution gain?"]
        model = "fake-synth"
        basis = ["SCORE: ventureability 0.50 (coverage 60%)"]

    asset = save_asset(session, synthetic_patent_bundle())
    save_score(session, asset, _ventureability(0.5, 0.7), routing="license")
    save_synthesis(session, asset, _Synth())

    detail = client.get(f"/asset/{asset.id}").text
    assert "Engine&#39;s reading" in detail or "Engine's reading" in detail
    assert "License to an instrument maker" in detail
    assert "Open questions for Day-0" in detail
    assert "Who pays for the resolution gain?" in detail


def test_dashboard_marks_low_evidence_as_review(client, session):
    from forge.repository import save_asset, save_score

    from .synthetic.assets import synthetic_patent_bundle

    asset = save_asset(session, synthetic_patent_bundle())
    save_score(session, asset, _ventureability(0.6, 0.2), routing="sprint")  # below floor
    ranked = client.get("/assets").text
    # T36: one signal per asset — the Engine's recommendation; an evidence-poor asset is
    # "Investigate" with the share known, never a confident score or market route.
    assert ">Investigate<" in ranked and ">known</abbr>" in ranked
    assert ">sprint<" not in ranked and "0.60" not in ranked
    assert "· review" in client.get("/board").text  # and flagged on the board card




# -- the five-step flow in the UI ---------------------------------------------
def _demo(seeded, prefix):
    from forge.db.models import Asset

    return seeded.query(Asset).filter(Asset.title.like(f"{prefix}%")).one()


def test_board_shows_each_step_with_the_next_action(client, seeded):
    home = client.get("/board").text
    for lane in ("1 · Screen", "2 · Map adopters", "3 · Validate", "4 · Decide", "5 · Execute"):
        assert lane in home
    assert "Confirm status, rights and know-how holder" in home   # hydrogen sensor, Step 1
    assert "Choose the path on the routing matrix" in home        # battery, Step 4
    assert "Sprint gate:" in home                                 # photonic, Step 5
    assert "agreed with the Engine" in home                       # Learn metric


def test_each_stage_opens_its_own_panel(client, seeded):
    screen = client.get(f"/asset/{_demo(seeded, 'Printed hydrogen').id}").text
    assert "Step 1 · Screen" in screen and "TTO confirmation" in screen and "Proposed reason" in screen
    mapping = client.get(f"/asset/{_demo(seeded, 'Soil-moisture').id}").text
    assert "Step 2 · Map adopters" in mapping and "AgriSense Devices Ltd" in mapping
    validate = client.get(f"/asset/{_demo(seeded, 'Enzymatic').id}").text
    assert "Step 3 · Validate" in validate and "Fit gate not passed yet" in validate
    decide = client.get(f"/asset/{_demo(seeded, 'Solid-state').id}").text
    assert "Step 4 · Decide" in decide and "Co-development Sprint · Engine" in decide
    assert "cycle life at 2C" in decide                           # the reason is shown
    execute = client.get(f"/asset/{_demo(seeded, 'Low-power').id}").text
    assert "Step 5 · Execute" in execute and "Venture Sprint" in execute and "✓ passed" in execute


def test_walk_an_asset_through_the_flow_over_http(client, seeded):
    from forge.db.models import Company
    from forge.workflow import get_stage

    asset = _demo(seeded, "Soil-moisture")                         # at Step 2
    url = f"/asset/{asset.id}"
    r = client.post(f"{url}/flow/advance", follow_redirects=False)
    assert r.status_code == 303 and "note=" in r.headers["location"]
    seeded.expire_all()
    assert get_stage(seeded, asset.id) == "validate"

    # An incomplete fit record is saved but the gate says exactly what is missing.
    agri = seeded.query(Company).filter_by(name="AgriSense Devices Ltd").one()
    r = client.post(f"{url}/flow/fit", data={"company_id": str(agri.id), "adopter_role": "producer",
                                             "outcome": "need_confirmed", "problem": "water bills"})
    assert "Still missing for the gate" in r.text
    r = client.post(f"{url}/flow/advance")
    assert "Not yet:" in r.text and "summary not yet confirmed" in r.text

    complete = {"company_id": str(agri.id), "adopter_role": "producer", "outcome": "need_confirmed",
                "interview_date": "2026-12-01", "problem": "irrigation scheduling by hand",
                "current_alternative": "timer-based valves", "consequence": "20% water overuse",
                "performance_required": "±2% moisture accuracy", "decision_maker": "Head of product",
                "why_asset_fits": "self-calibrating probes", "technical_gaps": "none",
                "company_confirmed": "on", "can_license": "on"}
    assert "passes the fit gate" in client.post(f"{url}/flow/fit", data=complete).text
    client.post(f"{url}/flow/trl", data={"band": "6-9", "prototype": "on"})
    client.post(f"{url}/flow/advance")
    seeded.expire_all()
    assert get_stage(seeded, asset.id) == "decide"
    assert "Licensing Sprint · Engine" in client.get(url).text      # existing company, ready

    r = client.post(f"{url}/flow/committee", data={"path": "licensing_sprint"})
    assert "names the responsible person" in r.text                 # lead required
    client.post(f"{url}/flow/committee", data={"path": "licensing_sprint", "sprint_lead": "TTO officer"})
    seeded.expire_all()
    assert get_stage(seeded, asset.id) == "execute"
    page = client.get(url).text
    assert "Complete asset package" in page and "Gate passed" in page


def test_park_needs_a_condition_in_the_ui(client, seeded):
    from forge.workflow import get_stage

    asset = _demo(seeded, "Enzymatic")
    r = client.post(f"/asset/{asset.id}/flow/park", data={"kind": "park", "reason": "no adopter"})
    assert "testable condition" in r.text
    client.post(f"/asset/{asset.id}/flow/park", data={
        "kind": "watch", "reason": "no adopter confirmed", "condition": "food-contact approval granted"})
    seeded.expire_all()
    assert get_stage(seeded, asset.id) == "watch"
    page = client.get(f"/asset/{asset.id}").text
    assert "food-contact approval granted" in page and "Reopen at the fit gate" in page


def test_flow_actions_are_permission_checked(client, seeded, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    asset = _demo(seeded, "Printed hydrogen")
    r = client.post(f"/asset/{asset.id}/flow/screening", data={
        "dormancy_status": "stalled", "rights_status": "clear"}, follow_redirects=False)
    assert r.status_code == 403
    monkeypatch.setenv("FORGE_ROLE", "committee")  # the committee cannot screen either
    r = client.post(f"/asset/{asset.id}/flow/screening", data={
        "dormancy_status": "stalled", "rights_status": "clear"}, follow_redirects=False)
    assert r.status_code == 403
    monkeypatch.setenv("FORGE_ROLE", "tto")
    r = client.post(f"/asset/{asset.id}/flow/screening", data={
        "dormancy_status": "stalled", "rights_status": "clear", "know_how_holder": "H. Ferrari"},
        follow_redirects=False)
    assert r.status_code == 303


# -- renewals, new IP, Matching Workspace ------------------------------------
def _asset(session, prefix):
    from forge.db.models import Asset

    return session.query(Asset).filter(Asset.title.like(f"{prefix}%")).one()


def test_board_shows_new_ip_briefs_and_renewals(client, seeded):
    r = client.get("/board").text
    assert "New IP · day-zero briefs" in r and "Self-healing polymer" in r
    assert "Renewals due" in r


def test_new_ip_brief_page_and_owner_gate(client, seeded, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    thesis = _asset(seeded, "Self-healing")
    page = client.get(f"/asset/{thesis.id}").text
    assert "Day-zero brief" in page and "Who takes it forward" in page
    assert "Brief done → Validate" not in page  # no owner yet
    r = client.post(f"/asset/{thesis.id}/flow/owner", data={"owner": "P. Gallo", "next_step": "meet Aeolus"})
    assert "Owner and next step saved" in r.text
    r = client.post(f"/asset/{thesis.id}/flow/advance")
    assert "Moved to 3 · Validate" in r.text


def test_filing_decision_needs_the_file_permission(client, session, monkeypatch):
    from forge.repository import save_asset
    from forge.workflow import start_new_ip

    from .synthetic.assets import synthetic_patent_bundle

    asset = save_asset(session, synthetic_patent_bundle())
    start_new_ip(session, asset, trigger="disclosure", actor="t2m")
    monkeypatch.setenv("FORGE_ROLE", "analyst")
    assert client.post(f"/asset/{asset.id}/flow/filing", data={"decision": "file"}).status_code == 403
    monkeypatch.setenv("FORGE_ROLE", "tto")
    r = client.post(f"/asset/{asset.id}/flow/filing", data={"decision": "file_narrow", "territories": "EP"})
    assert "Filing decision recorded" in r.text


def test_renewal_decision_over_http(client, seeded, monkeypatch):
    from forge.db.models import RenewalDecision

    enz = _asset(seeded, "Enzymatic")
    page = client.get(f"/asset/{enz.id}").text
    assert "Deadline 12 January 2027" in page and "Renewal · in" in page
    monkeypatch.setenv("FORGE_ROLE", "analyst")
    assert client.post(f"/asset/{enz.id}/flow/renewal",
                       data={"due_on": "2027-01-12", "decision": "renew"}).status_code == 403
    monkeypatch.setenv("FORGE_ROLE", "tto")
    r = client.post(f"/asset/{enz.id}/flow/renewal", data={"due_on": "2027-01-12", "decision": "let_lapse"})
    assert "documented rationale" in r.text
    r = client.post(f"/asset/{enz.id}/flow/renewal",
                    data={"due_on": "2027-01-12", "decision": "renew_narrowed", "rationale": "core claims only"})
    assert "renewal decision for 2027-01-12" in r.text
    seeded.expire_all()
    assert seeded.query(RenewalDecision).filter_by(asset_id=enz.id).one().decision == "renew_narrowed"


def test_workspace_home_registers_and_confidentiality(client, seeded, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "tto")
    page = client.get("/workspace?tab=registers").text
    assert "Matching Workspace" in page and "Open briefs" in page and "Watch list" in page
    assert "Graphene-oxide membrane" in client.get("/workspace?tab=capabilities").text  # tto may see it
    monkeypatch.setenv("FORGE_ROLE", "analyst")
    for tab in ("matches", "capabilities"):
        page = client.get(f"/workspace?tab={tab}").text
        assert "Graphene-oxide membrane" not in page and "confidential capabilit" in page
    from forge.db.models import WsCapability

    cap = seeded.query(WsCapability).filter_by(kind="disclosure").one()
    assert client.get(f"/workspace/capability/{cap.id}").status_code == 404


def test_workspace_match_walk_over_http(client, seeded, monkeypatch):
    from forge.db.models import WsMatch

    monkeypatch.setenv("FORGE_ROLE", "analyst")
    m = seeded.query(WsMatch).filter_by(state="proposed").one()
    r = client.post(f"/workspace/match/{m.id}/move", data={"to": "converted", "text": "x"})
    assert "cannot go from proposed" in r.text
    r = client.post(f"/workspace/match/{m.id}/move", data={"to": "in_dialogue"})
    assert "Now: In dialogue" in r.text
    r = client.post(f"/workspace/match/{m.id}/note", data={"text": "Site visit planned"})
    assert "Site visit planned" in r.text
    r = client.post(f"/workspace/match/{m.id}/move", data={"to": "direction_decided"})
    assert "say the direction decided" in r.text
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    assert client.post(f"/workspace/match/{m.id}/note", data={"text": "x"}).status_code == 403


def test_ai_draft_must_be_validated_before_matching_in_the_ui(client, seeded, monkeypatch):
    from forge.db.models import WsCapability, WsNeed

    monkeypatch.setenv("FORGE_ROLE", "analyst")
    draft = seeded.query(WsNeed).filter_by(status="draft").first()
    cap = seeded.query(WsCapability).filter_by(confidential=False).first()
    page = client.get(f"/workspace/need/{draft.id}").text
    assert "AI draft — not a Need yet" in page
    r = client.post("/workspace/match", data={"need_id": str(draft.id), "capability_id": str(cap.id)})
    assert "validate it before matching" in r.text
    r = client.post(f"/workspace/need/{draft.id}/validate")
    assert "is now a Need" in r.text


def test_partner_can_only_submit_needs(client, seeded, monkeypatch):
    from forge.db.models import WsNeed

    monkeypatch.setenv("FORGE_ROLE", "partner")
    assert client.get("/workspace").status_code == 403
    r = client.post("/workspace/need", data={"title": "Cooling for edge cabinets", "problem": "too hot",
                                             "source": "interview"})
    assert "sent to the T2M Unit" in r.text
    seeded.expire_all()
    assert seeded.query(WsNeed).filter_by(title="Cooling for edge cabinets").one().source == "partner_channel"


def test_researcher_opens_capabilities_and_disclosures_need_synthetic_in_dev(client, seeded, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "researcher")
    r = client.post("/workspace/capability", data={"title": "Secret thing", "description": "d", "kind": "disclosure"})
    assert "synthetic" in r.text
    r = client.post("/workspace/capability", data={"title": "Coating lab", "description": "blade coatings",
                                                   "kind": "competence"})
    assert "Capability opened" in r.text
    assert client.post("/workspace/match", data={"need_id": "x", "capability_id": "y"}).status_code == 403


def test_open_asset_as_capability(client, seeded, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "analyst")
    soil = _asset(seeded, "Soil-moisture")
    r = client.post(f"/asset/{soil.id}/capability")
    assert "Opened in the Matching Workspace" in r.text and "Soil-moisture" in r.text


# -- My work, portfolio, renewals (benchmark-derived redesign) -----------------
def test_my_work_splits_queue_by_role(client, seeded, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "tto")
    r = client.get("/").text  # default start screen
    assert "Needs your action" in r and "For your information" in r
    assert "Confirm status, rights and know-how holder" in r       # a TTO step
    committee = client.get("/my-work?as=committee").text
    head, _, fyi = committee.partition("For your information")
    assert "Choose the path on the routing matrix" in head
    assert "Confirm status, rights and know-how holder" in fyi      # someone else's, for information
    assert client.get("/my-work?as=nonsense").status_code == 200    # falls back to the role's view


def test_snooze_and_bring_back_over_http(client, seeded, monkeypatch):
    from forge.db.models import Snooze

    monkeypatch.setenv("FORGE_ROLE", "tto")
    monkeypatch.setenv("FORGE_USER", "ana")
    key = seeded.query(Snooze).count()
    assert key == 0
    page = client.get("/my-work?as=tto").text
    import re

    k = re.search(r'name="key" value="([^"]+)"', page).group(1)
    r = client.post("/my-work/snooze", data={"key": k, "until": "", "view": "tto"})
    assert "Snoozed until" in r.text and "Snoozed: 1" in r.text
    assert seeded.query(Snooze).filter_by(person="ana").count() == 1
    bad = client.post("/my-work/snooze", data={"key": k, "until": "2000-01-01", "view": "tto"})
    assert "after today" in bad.text
    gone = client.post("/my-work/snooze", data={"key": "asset:nope", "view": "tto"})
    assert "no longer open" in gone.text
    back = client.post("/my-work/unsnooze", data={"key": k, "view": "tto"})
    assert "Back in your queue" in back.text and "Snoozed:" not in back.text


def test_start_screen_choice_is_a_cookie(client, seeded):
    r = client.post("/start-screen", data={"choice": "portfolio"}, follow_redirects=False)
    assert r.status_code == 303 and "forge_start=portfolio" in r.headers["set-cookie"]
    client.cookies.clear()
    client.cookies.set("forge_start", "portfolio")
    assert client.get("/", follow_redirects=False).headers["location"] == "/portfolio"
    client.cookies.clear()
    client.cookies.set("forge_start", "board")
    assert client.get("/", follow_redirects=False).headers["location"] == "/board"
    assert client.post("/start-screen", data={"choice": "x"}).status_code == 400


def test_portfolio_views_filters_and_old_url(client, seeded):
    r = client.get("/assets")  # the old URL still lands on the portfolio
    assert r.url.path == "/portfolio" and "Saved views" in r.text
    allp = client.get("/portfolio").text
    assert "Low-power photonic interconnect" in allp and "Self-healing polymer" in allp
    newip = client.get("/portfolio?view=new_ip").text
    assert "Self-healing polymer" in newip and "Low-power photonic interconnect" not in newip
    committee = client.get("/portfolio?view=committee").text
    assert "Printed hydrogen leak sensor" not in committee
    q = client.get("/portfolio?q=photonic").text
    assert "Low-power photonic interconnect" in q and "Enzymatic" not in q
    s = client.get("/portfolio?stage=screen").text
    assert "Printed hydrogen leak sensor" in s


def test_portfolio_bulk_assign_wave_and_export(client, seeded, monkeypatch):
    from forge.db.models import Asset, AssetStage

    ids = [str(a.id) for a in seeded.query(Asset).order_by(Asset.title).limit(2)]
    stages_before = {r.asset_id: r.stage for r in seeded.query(AssetStage)}
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    assert client.post("/portfolio/bulk", data={"action": "assign", "owner": "x", "ids": ids}).status_code == 403
    exp = client.post("/portfolio/bulk", data={"action": "export", "ids": ids})
    assert exp.status_code == 200 and exp.headers["content-type"].startswith("text/csv")
    assert exp.text.count("\n") == 3  # header + two rows
    monkeypatch.setenv("FORGE_ROLE", "analyst")
    r = client.post("/portfolio/bulk", data={"action": "assign", "owner": "L. Conti", "ids": ids})
    assert "Owner L. Conti assigned to 2 asset(s)" in r.text
    r = client.post("/portfolio/bulk", data={"action": "wave", "wave": "2027-Q1 energy", "ids": ids})
    assert "added to wave" in r.text
    seeded.expire_all()
    rows = {str(r.asset_id): r for r in seeded.query(AssetStage)}
    assert all(rows[i].owner == "L. Conti" and rows[i].wave == "2027-Q1 energy" for i in ids)
    # bulk actions never move a stage
    assert {r.asset_id: r.stage for r in seeded.query(AssetStage) if r.asset_id in stages_before} == stages_before
    none = client.post("/portfolio/bulk", data={"action": "assign", "owner": "x"})
    assert "select at least one asset" in none.text


def test_renewals_page_decides_and_returns(client, seeded, monkeypatch):
    from datetime import date as _date

    from forge.db.models import Asset

    monkeypatch.setenv("FORGE_ROLE", "tto")
    page = client.get("/renewals").text
    assert "To decide" in page and "Engine suggests" in page
    if "Record decision" not in page:  # nothing due on the machine's date: nothing to post
        return
    import re

    aid, due = re.search(r'action="/asset/([^/]+)/flow/renewal".*?name="due_on" value="([^"]+)"', page, re.S).groups()
    r = client.post(f"/asset/{aid}/flow/renewal", data={"due_on": due, "decision": "renew", "back": "/renewals"})
    assert r.url.path == "/renewals" and "renewal decision for" in r.text and "Recently decided" in r.text
    title = seeded.get(Asset, __import__("uuid").UUID(aid)).title
    assert title in r.text.split("Recently decided")[1]
    assert _date.fromisoformat(due)


def test_asset_page_two_columns_blocking_vs_to_complete(client, seeded):
    enz = _asset(seeded, "Enzymatic")
    page = client.get(f"/asset/{enz.id}").text
    assert "Now · T2M Fellows" in page
    assert "To complete</b> (does not block)" in page and "inventor TRL not asked yet" in page
    # companies tab: where each tie comes from, and the last contact from the fit records
    companies = page.split('id="tab-companies"')[1].split('id="tab-why"')[0]
    assert "public record (CORDIS) · " in companies and ">layer 0</abbr>" in companies and "Last contact" in companies
    for tab in ("Why dormant", "Sources", "History"):
        assert f">{tab}</button>" in page
    assert 'id="renewal"' in page and "Engine's reading" in page and 'id="grounding"' in page
    solid = _asset(seeded, "Solid-state")
    blocked = client.get(f"/asset/{solid.id}").text
    assert "Condition to pass (blocks)" not in blocked  # decide: nothing blocks, the committee chooses


def test_workspace_triage_accept_dismiss_snooze(client, seeded, monkeypatch):
    from forge.db.models import Snooze, WsNeed

    monkeypatch.setenv("FORGE_ROLE", "analyst")
    monkeypatch.setenv("FORGE_USER", "fellow")
    page = client.get("/workspace").text
    assert "To triage" in page and "Predict blade icing" in page and ">Partner<" in page
    partner = seeded.query(WsNeed).filter_by(title="Predict blade icing before it stops the turbine").one()
    drafts = [n for n in seeded.query(WsNeed).filter_by(status="draft") if n.id != partner.id]
    # dismiss needs a reason, and keeps it
    r = client.post(f"/workspace/need/{drafts[0].id}/dismiss", data={"reason": ""})
    assert "say why" in r.text
    r = client.post(f"/workspace/need/{drafts[0].id}/dismiss", data={"reason": "duplicate"})
    assert "the reason is kept" in r.text
    seeded.expire_all()
    assert seeded.get(WsNeed, drafts[0].id).status == "dismissed"
    assert seeded.get(WsNeed, drafts[0].id).dismissed_reason == "duplicate"
    # snooze hides it from this person's triage only
    r = client.post(f"/workspace/need/{drafts[1].id}/snooze", data={"until": ""})
    assert "Snoozed until" in r.text and "Snoozed by you: 1" in r.text
    assert seeded.query(Snooze).filter_by(person="fellow").count() == 1
    # accept from triage returns to the workspace
    r = client.post(f"/workspace/need/{partner.id}/validate", data={"back": "/workspace"})
    assert r.url.path == "/workspace" and "is now a Need" in r.text
    seeded.expire_all()
    assert seeded.get(WsNeed, partner.id).status == "validated"
    assert client.post(f"/workspace/need/{partner.id}/dismiss", data={"reason": "x"}).url.path == "/workspace"
    for tab in ("needs", "capabilities", "registers", "bogus"):
        assert client.get(f"/workspace?tab={tab}").status_code == 200
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    assert client.post(f"/workspace/need/{drafts[2].id}/dismiss", data={"reason": "x"}).status_code == 403


def test_pages_speak_plainly_with_one_signal_per_asset(client, seeded):
    import re

    raw = client.get("/priorities").text
    assert 'title="market_pull dimension ←' in raw  # the record pointer is one hover away
    sl = re.sub(r'title="[^"]*"', "", raw)  # what is read without hovering
    assert "market_pull dimension" not in sl and "←" not in sl and "pull=" not in sl
    assert "Strong:" in sl and "To find out next" in sl
    port = client.get("/portfolio").text
    assert "Engine suggests" in port and ">Score<" not in port and ">Market<" not in port
    assert ">known</abbr>" in port and "in a sprint" in port
    from forge.db.models import Asset

    a = seeded.query(Asset).filter(Asset.title.like("Soil-moisture%")).one()
    page = client.get(f"/asset/{a.id}").text
    reading = page.split("<h2>Engine's reading</h2>", 1)[1][:900]
    assert "of the factors known" in reading and "ventureability" not in reading
    assert 'id="why"' in page and 'id="facts"' in page


def test_een_request_entered_over_http(client, seeded):
    from forge.db.models import WsNeed

    assert "EEN profile reference" in client.get("/workspace/need/new").text
    bad = client.post("/workspace/need", data={"title": "H2 leaks", "problem": "detect leaks early",
                                               "source": "een_request"})
    assert "profile reference" in bad.text
    r = client.post("/workspace/need", data={"title": "H2 leaks", "problem": "detect leaks early",
                                             "source": "een_request", "source_ref": "TRDE20240312001"})
    need = seeded.query(WsNeed).filter_by(title="H2 leaks").one()
    assert need.source_ref == "TRDE20240312001" and need.status == "validated"
    assert "EEN technology request" in client.get(r.url.path).text
    client.post("/workspace/need", data={"title": "Cooling 2", "problem": "x y", "source": "interview",
                                         "source_ref": "ignored"})
    assert seeded.query(WsNeed).filter_by(title="Cooling 2").one().source_ref is None


def test_partner_submission_waits_in_triage(session):
    from forge.workspace import create_need

    n = create_need(session, title="Cool edge cabinets", problem="fans fail in dust", source="partner_channel",
                    entered_by="partner")
    assert n.status == "draft"


def test_follow_up_button_over_http(client, seeded, monkeypatch):
    import re

    from forge.db.models import FollowUp

    enz = _asset(seeded, "Enzymatic")
    page = client.get(f"/asset/{enz.id}").text
    assert "Waiting for a reply" in page and ">Follow up</summary>" in page and "no reply · " in page
    cid = re.search(r'action="/asset/[^/]+/flow/follow-up">\s*<input type="hidden" name="company_id" value="([^"]+)"',
                    page).group(1)
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    assert client.post(f"/asset/{enz.id}/flow/follow-up", data={"company_id": cid}).status_code == 403
    monkeypatch.setenv("FORGE_ROLE", "analyst")
    r = client.post(f"/asset/{enz.id}/flow/follow-up", data={"company_id": cid, "channel": "email",
                                                              "note": "resent summary"})
    assert "Follow-up to EcoMonomer Chemicals BV recorded" in r.text and "reply expected by" in r.text
    assert "Follow-ups so far (1)" in r.text and "followed up" in r.text
    assert seeded.query(FollowUp).count() == 1
    bad = client.post(f"/asset/{enz.id}/flow/follow-up", data={"company_id": "nope"})
    assert "unknown company" in bad.text
    # the portfolio shows the date and the asset is no longer stuck
    row = client.get("/portfolio?q=Enzymatic").text
    assert "scheduled ·" in row and "stuck 35 d" not in row


# -- CSV import (portfolio + relationships) ----------------------------------------------
def test_import_preview_then_apply(client, session, monkeypatch):
    import re
    from pathlib import Path

    from forge.db.models import Asset, Relationship

    monkeypatch.setenv("FORGE_ROLE", "tto")
    page = client.get("/import")
    assert page.status_code == 200 and "Check the file" in page.text
    data = (Path(__file__).resolve().parents[1] / "docs/import/portfolio_example.csv").read_bytes()
    pv = client.post("/import/preview", data={"kind": "portfolio", "licence": "synthetic"},
                     files={"file": ("portfolio_example.csv", data, "text/csv")})
    assert pv.status_code == 200
    assert "SYN-2019-014" in pv.text and "Import 3 row(s)" in pv.text
    assert session.query(Asset).count() == 0  # the preview writes nothing
    payload = re.search(r'name="payload" value="([^"]+)"', pv.text).group(1)
    done = client.post("/import/apply", data={"kind": "portfolio", "licence": "synthetic",
                                              "filename": "portfolio_example.csv", "payload": payload},
                       follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"].startswith("/portfolio?note=")
    assert session.query(Asset).count() == 3

    rel = (Path(__file__).resolve().parents[1] / "docs/import/relationships_example.csv").read_bytes()
    pv = client.post("/import/preview", data={"kind": "relationships", "licence": "synthetic"},
                     files={"file": ("ties.csv", rel, "text/csv")})
    payload = re.search(r'name="payload" value="([^"]+)"', pv.text).group(1)
    client.post("/import/apply", data={"kind": "relationships", "licence": "synthetic",
                                       "filename": "ties.csv", "payload": payload})
    assert session.query(Relationship).count() == 3


def test_import_shows_row_errors_and_refuses_real_data(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "analyst")
    bad = client.post("/import/preview", data={"kind": "portfolio", "licence": "synthetic"},
                      files={"file": ("x.csv", b"ref;title\nA;\n", "text/csv")})
    assert "Line 2" in bad.text and "missing title" in bad.text and "/import/apply" not in bad.text
    real = client.post("/import/preview", data={"kind": "portfolio", "licence": "internal"},
                       files={"file": ("x.csv", b"ref;title\nA;X\n", "text/csv")})
    assert "synthetic" in real.text and "/import/apply" not in real.text
    monkeypatch.setenv("FORGE_ROLE", "committee")
    assert client.get("/import").status_code == 403


# -- Layer 2: "I know this company" --------------------------------------------------
def test_researcher_reports_a_company_and_tto_verifies(client, seeded, monkeypatch):
    from forge.db.models import Asset, Relationship
    from forge.workflow import get_stage

    asset = next(a for a in seeded.query(Asset).all() if get_stage(seeded, a.id) == "map_adopters")
    monkeypatch.setenv("FORGE_ROLE", "researcher")
    monkeypatch.setenv("FORGE_USER", "Marco Ferri")
    page = client.get(f"/asset/{asset.id}")
    assert "I know a company that could use this" in page.text
    r = client.post(f"/asset/{asset.id}/flow/tie", data={
        "company": "Fjord Synthetic Robotics AS", "track": "producer", "how_known": "their CTO did a PhD here",
        "type": "alumni_employer", "since": "2019"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("#companies") and "error" not in r.headers["location"]
    page = client.get(f"/asset/{asset.id}")
    assert "Fjord Synthetic Robotics AS" in page.text and "to verify" in page.text
    bad = client.post(f"/asset/{asset.id}/flow/tie", data={
        "company": "X Corp", "track": "customer", "how_known": "write to a@b.example"}, follow_redirects=False)
    assert "error=" in bad.headers["location"]
    rel = seeded.execute(__import__("sqlalchemy").select(Relationship).where(
        Relationship.reported_by == "Marco Ferri")).scalar_one()
    assert client.post(f"/asset/{asset.id}/flow/tie/{rel.id}/verify").status_code == 403  # researcher can't
    monkeypatch.setenv("FORGE_ROLE", "tto")
    monkeypatch.setenv("FORGE_USER", "Giulia Bassi")
    client.post(f"/asset/{asset.id}/flow/tie/{rel.id}/verify")
    seeded.expire_all()
    assert seeded.get(Relationship, rel.id).verified_by == "Giulia Bassi"
    monkeypatch.setenv("FORGE_ROLE", "committee")
    assert client.post(f"/asset/{asset.id}/flow/tie", data={"company": "Y", "track": "customer",
                                                            "how_known": "x"}).status_code == 403



# -- adding assets: one entry page + upload review ----------------------------------
_EP_DOC = (
    "(19) European Patent Office\n(11) EP 3 456 789 B1\n(12) EUROPEAN PATENT SPECIFICATION\n"
    "(45) Date of publication and mention of the grant of the patent: 14.08.2021\n"
    "(21) Application number: 17812345.6\n(22) Date of filing: 03.11.2017\n"
    "(51) Int Cl.: C09D 5/08 (2006.01)\n(73) Proprietor: Synthetic University 20100 Milano (IT)\n"
    "(72) Inventors:\n• ROSSI, Mario 20100 Milano (IT)\n• NERI, Anna 20121 Milano (IT)\n"
    "(54) SELF-HEALING COATING FOR OFFSHORE STEEL\n(57) Abstract\n"
    "A coating with microcapsules repairs scratches in salt water.\n\n"
    "What is claimed is:\n1. A coating comprising microcapsules of a healing agent.\n"
).encode("utf-8")


def test_add_page_offers_every_way_in(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "analyst")
    page = client.get("/new").text
    for text in ("A published patent number", "A document (PDF or text)", "Many cases at once (CSV)", "Type it in"):
        assert text in page
    assert client.get("/new/form").status_code == 200
    monkeypatch.setenv("FORGE_ROLE", "tto")  # imports, but does not ingest by number or file
    page = client.get("/new").text
    assert "Many cases at once" in page and "Type it in" not in page
    monkeypatch.setenv("FORGE_ROLE", "committee")
    assert client.get("/new").status_code == 403


def test_upload_review_reads_the_front_page_and_grounds_each_field(client, session, monkeypatch):
    from forge.db.models import Asset

    monkeypatch.setenv("FORGE_ROLE", "admin")
    monkeypatch.setenv("FORGE_USER", "Giulia Bassi")
    page, r = _review_and_save(client, "ep.txt", _EP_DOC, change={"fee_status": "paid", "inventors": "ROSSI, Mario"})
    assert "EP3456789B1" in page.text and "INID (72)" in page.text
    assert r.status_code == 303 and r.headers["location"].startswith("/asset/")
    asset = session.query(Asset).one()
    assert asset.key_dates == {"filing_date": "2017-11-03", "grant_date": "2021-08-14"}
    assert asset.owners == ["Synthetic University"] and asset.legal_status == "granted"
    assert asset.classification_codes == ["C09D 5/08"]
    by_field = {}
    for p in asset.provenance:
        by_field.setdefault(p.field_name, set()).add(p.source.source_type)
    assert by_field["owners"] == {"upload"} and by_field["key_dates"] == {"upload"}
    assert by_field["fee_status"] == {"manual"}  # typed by the reviewer
    assert by_field["inventors"] == {"manual"}  # corrected by the reviewer
    manual = next(p for p in asset.provenance if p.field_name == "fee_status")
    assert "Giulia Bassi" in manual.source.locator
    # the same file again: the review warns about the duplicate
    again = client.post("/upload", files={"file": ("ep.txt", _EP_DOC, "text/plain")}, data={"licence": "public"})
    assert "already uploaded" in again.text


def test_upload_review_cannot_be_forged(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    _, r = _review_and_save(client, "ep.txt", _EP_DOC, change={"token": "eyJ4IjoxfQ==.deadbeef"})
    assert r.status_code == 303 and r.headers["location"].startswith("/upload?error=")
    from forge.db.models import Asset

    assert session.query(Asset).count() == 0


_THESIS_DOC = (
    "Doctoral thesis — Synthetic University, Department of Chemistry\n"
    "Low-temperature catalysts for green ammonia\n"
    "Author: Elena Russo\n"
    "Project AMMO-LT, ended 30 June 2022. The results are owned by Synthetic University.\n\n"
    "Abstract\nA ruthenium-free catalyst converts nitrogen to ammonia at 250 °C.\n"
).encode("utf-8")


class _FakeDocLLM:
    model = "fake-model"

    def complete(self, system, user, *, json_schema=None, max_tokens=None):
        import json as _json

        from forge.llm.provider import LLMResponse

        return LLMResponse(model="fake-model", usage={}, text=_json.dumps({
            "inventors": {"value": ["Elena Russo"], "quote": "Author: Elena Russo"},
            "owners": {"value": ["Synthetic University"], "quote": "owned by Synthetic University"},
            "end_date": {"value": "2022-06-30", "quote": "ended 30 June 2022"},
            "asset_type": {"value": "thesis", "quote": "Doctoral thesis"},
            "project": {"value": "AMMO-LT", "quote": "Project AMMO-LT"},
            "co_owners": {"value": ["Invented Partner GmbH"], "quote": "co-owned by Invented Partner GmbH"},
        }))


def test_thesis_upload_uses_the_llm_and_grounds_each_value_to_its_quote(client, session, monkeypatch):
    from forge.db.models import Asset
    from forge.web import adding

    monkeypatch.setenv("FORGE_ROLE", "admin")
    monkeypatch.setattr(adding, "document_llm", lambda config_dir, gov: (_FakeDocLLM(), ""))
    page, r = _review_and_save(client, "thesis.txt", _THESIS_DOC)
    assert "Fields read by the LLM (fake-model)" in page.text
    assert "Project: <b>AMMO-LT</b>" in page.text
    assert "co_owners: quote not found" in page.text  # the invented partner is dropped
    assert 'value="thesis" selected' in page.text
    assert "Project end date" in page.text and "Grant date" not in page.text
    assert r.status_code == 303
    asset = session.query(Asset).one()
    assert asset.asset_type.value == "thesis"
    assert asset.inventors == ["Elena Russo"] and asset.owners == ["Synthetic University"]
    assert asset.co_owners in (None, [])
    assert asset.key_dates == {"end_date": "2022-06-30"}
    notes = {p.field_name: p for p in asset.provenance}
    assert notes["owners"].source.source_type == "upload"
    assert "LLM (fake-model)" in notes["owners"].note and "owned by Synthetic University" in notes["owners"].note
    assert "ended 30 June 2022" in notes["key_dates"].note


def test_deliverable_upload_without_llm_key_says_so_and_still_works(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")
    monkeypatch.delenv("FORGE_LLM_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    page, r = _review_and_save(client, "deliverable.txt", _RESULT_DOC)
    assert "headings only" in page.text and "FORGE_LLM_API_KEY" in page.text
    assert "project end date" in page.text  # flagged as missing, with why
    assert r.status_code == 303


def test_llm_failure_never_blocks_the_upload(client, session, monkeypatch):
    from forge.web import adding

    class Boom:
        def complete(self, *a, **k):
            raise TimeoutError("slow")

    monkeypatch.setenv("FORGE_ROLE", "admin")
    monkeypatch.setattr(adding, "document_llm", lambda config_dir, gov: (Boom(), ""))
    page, r = _review_and_save(client, "deliverable.txt", _RESULT_DOC)
    assert "LLM call failed (TimeoutError)" in page.text
    assert r.status_code == 303


def test_patent_upload_never_calls_the_llm(client, session, monkeypatch):
    from forge.web import adding

    class Never:
        def complete(self, *a, **k):
            raise AssertionError("patents are read by INID rules")

    monkeypatch.setenv("FORGE_ROLE", "admin")
    monkeypatch.setattr(adding, "document_llm", lambda config_dir, gov: (Never(), ""))
    page, r = _review_and_save(client, "ep.txt", _EP_DOC)
    assert r.status_code == 303 and "Fields read by the LLM" not in page.text


def test_ingest_epo_reads_a_number_typed_with_spaces(client, monkeypatch):
    from forge.connectors.epo_ops import connector as conn_mod

    seen = []

    def fake_run(self, refs, session, policy=None):
        seen.extend(refs)
        raise RuntimeError("stop here")

    monkeypatch.setenv("FORGE_ROLE", "admin")
    monkeypatch.setenv("FORGE_EPO_OPS_KEY", "k")
    monkeypatch.setenv("FORGE_EPO_OPS_SECRET", "s")
    monkeypatch.setattr(conn_mod.EpoOpsConnector, "run", fake_run)
    client.post("/ingest-epo", data={"refs": "US 2025/0041349 A1"}, follow_redirects=False)
    assert seen == ["US20250041349A1"]


def test_mock_funding_is_labelled_synthetic_on_the_asset_page(client, seeded, monkeypatch):
    from forge.db.models import Evidence

    monkeypatch.setenv("FORGE_ROLE", "admin")
    ev = seeded.query(Evidence).filter(Evidence.stream == "S1_funding").first()
    assert ev is not None and ev.snippet.startswith("[synthetic demo data]")
    page = client.get(f"/asset/{ev.asset_id}").text
    assert "synthetic data</span>" in page


# -- asset dossier (T25) ----------------------------------------------------------
_TRIAL = (b"Synthetic test report (invented data).\nThe prototype reached a sensitivity of 1.2 nT at 25 C.\n"
          b"Above 60 C the signal degrades.\n")


class _FakeDossierLLM:
    model = "fake-model"

    def complete(self, system, user, *, json_schema=None, max_tokens=None):
        import json as _json

        from forge.llm.provider import LLMResponse

        return LLMResponse(model="fake-model", usage={}, text=_json.dumps({"facts": [
            {"type": "performance", "statement": "Sensitivity of 1.2 nT at 25 C.",
             "quote": "The prototype reached a sensitivity of 1.2 nT at 25 C."},
            {"type": "limit", "statement": "Fails at 90 C.", "quote": "fails at 90 C"},
        ]}))


def _dossier_asset(session):
    from forge.db.models import Asset, AssetType

    a = Asset(asset_type=AssetType.patent, source_layer="L1.test", title="Synthetic sensor")
    session.add(a)
    session.commit()
    return a


def _upload(client, asset, **data):
    form = {"kind": "test_results", "doc_date": "2023-03-20", "confidentiality": "internal",
            "licence": "synthetic"}
    form.update(data)
    return client.post(f"/asset/{asset.id}/flow/document", data=form,
                       files={"file": ("trial.txt", _TRIAL, "text/plain")}, follow_redirects=False)


def test_dossier_upload_reads_quoted_facts_and_shows_them(client, session, monkeypatch):
    from forge.web import flow as _flow  # noqa: F401
    from forge.web import adding

    monkeypatch.setenv("FORGE_ROLE", "analyst")
    monkeypatch.setenv("FORGE_USER", "ana")
    monkeypatch.setattr(adding, "document_llm", lambda config_dir, gov: (_FakeDossierLLM(), ""))
    asset = _dossier_asset(session)
    r = _upload(client, asset)
    assert r.status_code == 303 and r.headers["location"].endswith("#dossier")
    assert "kept 1 quoted fact" in r.headers["location"].replace("%20", " ")
    page = client.get(f"/asset/{asset.id}").text
    assert "Sensitivity of 1.2 nT at 25 C." in page and "read by the Engine" in page
    assert "Fails at 90 C." not in page
    assert 'id="tab-dossier"' in page and "synthetic data" in page
    # the same file again is refused, with the reason
    again = _upload(client, asset)
    assert "already%20in%20the%20dossier" in again.headers["location"]


def test_dossier_without_llm_key_keeps_the_document_and_allows_manual_facts(client, session, monkeypatch):
    from forge.db.models import AssetDocument

    monkeypatch.setenv("FORGE_ROLE", "researcher")
    monkeypatch.setenv("FORGE_USER", "elena")
    monkeypatch.delenv("FORGE_LLM_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    asset = _dossier_asset(session)
    r = _upload(client, asset)
    assert "not%20read%20by%20the%20Engine" in r.headers["location"]
    doc = session.query(AssetDocument).one()
    assert doc.read_status == "not_read"
    ok = client.post(f"/asset/{asset.id}/flow/document/{doc.id}/fact", data={
        "fact_type": "limit", "statement": "Degrades above 60 C.", "quote": "Above 60 C the signal degrades."},
        follow_redirects=False)
    assert "Fact%20added" in ok.headers["location"]
    bad = client.post(f"/asset/{asset.id}/flow/document/{doc.id}/fact", data={
        "fact_type": "limit", "statement": "Breaks.", "quote": "it breaks"}, follow_redirects=False)
    assert "quote%20not%20found" in bad.headers["location"]
    assert "added by elena" in client.get(f"/asset/{asset.id}").text


def test_dossier_permissions_and_confidential_documents(client, session, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    asset = _dossier_asset(session)
    assert _upload(client, asset).status_code == 403
    monkeypatch.setenv("FORGE_ROLE", "tto")
    monkeypatch.setenv("FORGE_USER", "giulia")
    monkeypatch.delenv("FORGE_LLM_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    _upload(client, asset, confidentiality="confidential", title="Confidential trial")
    assert "Confidential trial" in client.get(f"/asset/{asset.id}").text
    monkeypatch.setenv("FORGE_ROLE", "analyst")
    monkeypatch.setenv("FORGE_USER", "ana")
    page = client.get(f"/asset/{asset.id}").text
    assert "Confidential trial" not in page and "1 confidential document(s) hidden" in page
    # development: an internal document cannot carry a public licence; real ones are refused
    r = _upload(client, asset, licence="public")
    assert "cannot%20carry%20a%20public%20licence" in r.headers["location"]


def test_dossier_llm_failure_keeps_the_document(client, session, monkeypatch):
    from forge.db.models import AssetDocument
    from forge.web import adding

    class Boom:
        def complete(self, *a, **k):
            raise RuntimeError("provider down")

    monkeypatch.setenv("FORGE_ROLE", "analyst")
    monkeypatch.setattr(adding, "document_llm", lambda config_dir, gov: (Boom(), ""))
    asset = _dossier_asset(session)
    r = _upload(client, asset)
    assert "could%20not%20read%20it" in r.headers["location"]
    session.expire_all()
    doc = session.query(AssetDocument).one()
    assert doc.read_status == "failed" and "provider down" in doc.read_note
    assert "Read with the Engine" in client.get(f"/asset/{asset.id}").text


# -- technology assessment card (T26) -----------------------------------------------
def test_technology_card_on_the_asset_page(client, session, monkeypatch):
    from forge.db.models import Asset, AssessmentItem, AssetType
    from forge.web import adding

    from .test_assessment import ABSTRACT, ITEMS, CardLLM

    a = Asset(asset_type=AssetType.patent, source_layer="L1.test", title="Synthetic NV", abstract=ABSTRACT)
    session.add(a)
    session.commit()
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    page = client.get(f"/asset/{a.id}").text
    assert 'id="card"' in page and "not yet read by the Engine" in page and "Missing evidence" in page
    assert "Read the texts" not in page  # viewers cannot run it
    assert client.post(f"/asset/{a.id}/flow/assess").status_code == 403

    monkeypatch.setenv("FORGE_ROLE", "analyst")
    monkeypatch.delenv("FORGE_LLM_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    r = client.post(f"/asset/{a.id}/flow/assess", follow_redirects=False)
    assert "cannot%20read%20the%20texts" in r.headers["location"] and r.headers["location"].endswith("#card")

    monkeypatch.setattr(adding, "document_llm", lambda config_dir, gov: (CardLLM(ITEMS[:4]), ""))
    r = client.post(f"/asset/{a.id}/flow/assess", follow_redirects=False)
    assert "3%20quoted%20line" in r.headers["location"]
    page = client.get(f"/asset/{a.id}").text
    assert "vs SQUID magnetometers" in page and "claimed" in page and "read by the Engine (fake-model)" in page
    item = session.query(AssessmentItem).filter_by(section="advantage").one()
    client.post(f"/asset/{a.id}/flow/assessment/{item.id}/reject")
    session.expire_all()
    assert session.get(AssessmentItem, item.id).status == "rejected"
    assert "vs SQUID magnetometers" not in client.get(f"/asset/{a.id}").text

    class Boom:
        def complete(self, *a, **k):
            raise RuntimeError("provider down")

    monkeypatch.setattr(adding, "document_llm", lambda config_dir, gov: (Boom(), ""))
    r = client.post(f"/asset/{a.id}/flow/assess", follow_redirects=False)
    assert "previous%20card%20is%20unchanged" in r.headers["location"]
    session.expire_all()
    assert session.query(AssessmentItem).filter_by(status="active").count() == 2


# -- opportunities with the requirement gap (T27) -----------------------------------
def test_opportunities_tab(client, session, monkeypatch):
    from forge.db.models import Opportunity
    from forge.enrichment.dossier import read_document
    from forge.web import adding

    from .test_dossier import GOOD, FakeLLM as FactLLM, _doc
    from .test_assessment import _asset
    from .test_opportunity import BLADE, OppLLM, _profile

    asset = _asset(session)
    doc = _doc(session, asset)
    read_document(session, doc, FactLLM(GOOD))
    _profile(session, asset)
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    page = client.get(f"/asset/{asset.id}").text
    assert 'id="tab-opps"' in page and "Draft the opportunities" not in page
    assert client.post(f"/asset/{asset.id}/flow/opportunities").status_code == 403

    monkeypatch.setenv("FORGE_ROLE", "analyst")
    monkeypatch.setenv("FORGE_USER", "ana")
    monkeypatch.setattr(adding, "document_llm", lambda config_dir, gov: (OppLLM([BLADE]), ""))
    r = client.post(f"/asset/{asset.id}/flow/opportunities", follow_redirects=False)
    assert r.headers["location"].endswith("#opportunities") and "1%20application" in r.headers["location"]
    page = client.get(f"/asset/{asset.id}").text
    assert "assumed — to verify" in page and "inventors' application" in page and "Short by 0.2" in page
    opp = session.query(Opportunity).one()
    r = client.post(f"/asset/{asset.id}/flow/opportunity/{opp.id}/requirement", data={
        "statement": "Operators need at most 1.5 nT/√Hz.", "metric": "sensitivity", "threshold": "1.5",
        "unit": "nT/√Hz", "direction": "at_most", "interview": "Invented Wind Services, 3 Dec"},
        follow_redirects=False)
    assert "sourced" in r.headers["location"]
    assert "Meets it" in client.get(f"/asset/{asset.id}").text
    r = client.post(f"/asset/{asset.id}/flow/opportunity/{opp.id}/reject", data={"note": "no budget"},
                    follow_redirects=False)
    assert "not%20credible" in r.headers["location"]
    assert "Marked not credible" in client.get(f"/asset/{asset.id}").text


# -- company discovery beyond the graph (T28) ----------------------------------------
def test_discovery_on_the_companies_tab(client, session, monkeypatch):
    from forge.db.models import CompanyCandidate, NeedHypothesis
    from forge.streams.s1_public import PublicFundingIndex
    from forge.web import flow

    from .test_discovery import PATENTS, FakeEPO, _projects, _ready

    asset = _ready(session)
    monkeypatch.setattr(flow, "discovery_sources", lambda config_dir: (
        PublicFundingIndex(_projects()), FakeEPO(PATENTS), {}))
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    page = client.get(f"/asset/{asset.id}").text
    assert 'id="discovery"' in page and "Search public sources" not in page
    assert client.post(f"/asset/{asset.id}/flow/discover").status_code == 403

    monkeypatch.setenv("FORGE_ROLE", "analyst")
    monkeypatch.setenv("FORGE_USER", "ana")
    r = client.post(f"/asset/{asset.id}/flow/discover", follow_redirects=False)
    assert r.headers["location"].endswith("#discovery") and "3%20compan" in r.headers["location"]
    page = client.get(f"/asset/{asset.id}").text
    assert "SYNTHETIC TURBINES AG" in page and "cordis.europa.eu/project/id/101" in page
    assert "Applicant of 2 neighbouring patents" in page
    cand = session.query(CompanyCandidate).filter_by(name="SYNTHETIC TURBINES AG").one()
    r = client.post(f"/asset/{asset.id}/flow/candidate/{cand.id}/promote", data={"role": "licensee"},
                    follow_redirects=False)
    assert "added%20to%20the%20adopter%20list" in r.headers["location"]
    session.expire_all()
    assert session.query(NeedHypothesis).one().track.value == "producer"
    other = session.query(CompanyCandidate).filter_by(status="candidate").first()
    r = client.post(f"/asset/{asset.id}/flow/candidate/{other.id}/dismiss", data={"note": ""},
                    follow_redirects=False)
    assert "say%20why" in r.headers["location"]
    page = client.get(f"/asset/{asset.id}").text
    assert "added as lead by ana" in page


def test_why_dormant_tab_and_portfolio_show_the_ten_causes(client, seeded, monkeypatch):
    enz = _asset(seeded, "Enzymatic")
    page = client.get(f"/asset/{enz.id}").text
    why = page.split('id="tab-why"')[1].split('id="tab-sources"')[0]
    for label in ("Technical", "Economic", "Market", "Application", "IP and rights", "Team", "Timing",
                  "Visibility", "Resources", "Information gap"):
        assert f"<b>{label}</b>" in why
    assert "of 9 causes without evidence either way" in why and "Check:" in why
    monkeypatch.setenv("FORGE_ROLE", "tto")  # the TTO may name a broader cause at screening
    ph = _demo(seeded, "Printed hydrogen")
    assert '<optgroup label="Broader cause">' in client.get(f"/asset/{ph.id}").text
    r = client.post(f"/asset/{ph.id}/flow/screening", data={
        "dormancy_status": "stalled", "rights_status": "clear", "inactivity_reason": "visibility"})
    why = r.text.split('id="tab-why"')[1].split('id="tab-sources"')[0]
    assert "TTO screening names this as the reason (visibility)" in why and "named by the TTO" in why
    pf = client.get("/diagnosis").text
    assert "Ten causes across" in pf and "Leading cause" in pf and "Information gap" in pf


def test_priority_card_and_shortlist_with_capacity_line(client, seeded):
    enz = _asset(seeded, "Enzymatic")
    page = client.get(f"/asset/{enz.id}").text
    card = page.split('id="priority"')[1].split('id="card"')[0]
    assert "Engine's recommendation (the committee decides)" in card and "Factors and weights" in card
    assert any(lbl in card for lbl in ("Advance", "Investigate", "Park", "Release candidate"))
    assert ">Shortlist</a>" in page  # sidebar
    sl = client.get("/priorities?capacity=2").text
    assert 'id="shortlist"' in sl and "Capacity line" in sl and "first out:" in sl
    assert client.get("/priorities?capacity=0").status_code == 200
    assert "Capacity line" not in client.get("/priorities?capacity=500").text


def test_evaluate_as_of_from_the_asset_page(client, seeded, monkeypatch):
    enz = _asset(seeded, "Enzymatic")
    page = client.get(f"/asset/{enz.id}").text
    assert 'id="evaluate"' in page and f'action="/asset/{enz.id}/flow/evaluate"' in page
    r = client.post(f"/asset/{enz.id}/flow/evaluate", data={"as_of": "2022-06-30"})
    assert r.url.path.startswith(f"/asset/{enz.id}/evaluation/")
    assert "Evaluation as of 2022-06-30" in r.text and "leak check <b>passed</b>" in r.text
    assert "What the Engine knew" in r.text and "left out" in r.text
    j = client.get(r.url.path + ".json")
    assert j.status_code == 200 and j.json()["manifest"]["as_of"] == "2022-06-30"
    assert "As of 2022-06-30" in client.get(f"/asset/{enz.id}").text  # listed on the asset page
    bad = client.post(f"/asset/{enz.id}/flow/evaluate", data={"as_of": "2999-01-01"})
    assert "must be in the past" in bad.text
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    assert client.post(f"/asset/{enz.id}/flow/evaluate", data={"as_of": "2022-06-30"},
                       follow_redirects=False).status_code == 403
    assert client.get(r.url.path).status_code == 200  # a viewer may read a run
    assert client.get(f"/asset/{enz.id}/evaluation/{__import__('uuid').uuid4()}").status_code == 404


def test_assessment_report_a_to_e_and_template(client, seeded):
    enz = _asset(seeded, "Enzymatic")
    page = client.get(f"/asset/{enz.id}/report").text
    for letter in "ABCDE":
        assert f'id="section-{letter}"' in page
    assert "FORGE Asset Assessment Report" in page and "Source:" in page
    assert f'href="/asset/{enz.id}/report"' in client.get(f"/asset/{enz.id}").text
    md = client.get(f"/asset/{enz.id}/report.md")
    assert md.status_code == 200 and "## E. Recommendation" in md.text and "attachment" in md.headers["content-disposition"]
    assert "## A. Technology" in client.get("/report/template.md").text
    r = client.post(f"/asset/{enz.id}/flow/evaluate", data={"as_of": "2023-06-30"})
    assert "Streams" in r.text
    run_path = r.url.path
    rr = client.get(run_path + "/report").text
    assert "evaluation as of 2023-06-30" in rr and 'id="section-E"' in rr
    assert "## B. Diagnosis" in client.get(run_path + "/report.md").text
    assert client.get(f"/asset/{enz.id}/report.md".replace(str(enz.id), "nope")).status_code == 404


def test_contamination_probe_without_a_key_says_so(client, seeded, monkeypatch):
    monkeypatch.delenv("FORGE_LLM_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    enz = _asset(seeded, "Enzymatic")
    r = client.post(f"/asset/{enz.id}/flow/evaluate", data={"as_of": "2023-06-30", "probe": "1"})
    assert "contamination probe not run" in r.text


def _renewal_card(client, asset_id):
    import re

    card = client.get(f"/asset/{asset_id}").text.split('id="renewal"', 1)[1].split("<!-- facts", 1)[0]
    return card, int(re.search(r"Renewal · in (\d+) days", card).group(1))


def test_asset_page_is_compact_until_it_matters(client, seeded):
    """T37: missing evidence, renewal and hypotheses fold away; nothing is lost."""
    import re

    from forge.db.models import Asset
    from forge.web.home import hypothesis_parts

    photonic = seeded.query(Asset).filter(Asset.title.like("Low-power photonic%")).one()
    page = client.get(f"/asset/{photonic.id}").text
    # missing evidence: one summary line, the list and copyable questions behind it
    summary = re.search(r'<details id="missing-evidence"[^>]*><summary[^>]*>(.*?)</summary>', page, re.S).group(1)
    assert "of 9 in place" in summary and "to ask" in summary and "measured performance" in summary
    assert 'Questions about "Low-power photonic' in page and "Copy the questions" in page
    # hypotheses: one line that keeps the word, the test behind a click
    assert '<summary style="cursor:pointer">Hypothesis: ' in page
    parts = hypothesis_parts("Hypothesis (unvalidated, not a confirmed need): A may need B — falsifiable by asking C")
    assert parts == {"short": "Hypothesis: A may need B", "rest": "Falsifiable by asking C"}
    assert hypothesis_parts("weak lead")["short"] == "Hypothesis: weak lead"


def test_renewal_card_is_compact_until_the_expand_window(client, seeded):
    from forge.db.models import Asset
    from forge.renewal import load_renewal_config

    expand = load_renewal_config("config/renewal.yaml").expand_within_days
    for title in ("Low-power photonic%", "Enzymatic%"):  # the demo deadlines move with today's date
        asset = seeded.query(Asset).filter(Asset.title.like(title)).one()
        card, days = _renewal_card(client, asset.id)
        urgent = days <= expand
        assert ("border:2px solid var(--warn)" in card.split(">", 1)[0]) is urgent
        assert ("<details open>" in card) is urgent and ("<details >" in card) is not urgent


def test_sidebar_groups_analysis_and_glossary_explains_terms(client, seeded, monkeypatch):
    """T38: navigation only — the Analysis group folds for day-to-day roles; terms explain themselves."""
    import re

    from forge.db.models import Asset
    from forge.web.home import _term, load_glossary

    def analysis_open(html):
        return re.search(r'<details class="navgrp" (open)?', html).group(1) == "open"

    monkeypatch.setenv("FORGE_ROLE", "tto")
    port = client.get("/portfolio").text
    assert not analysis_open(port) and 'href="/usefulness"' in port  # folded, still one click away
    assert analysis_open(client.get("/usefulness").text)  # open on its own pages
    assert client.get("/diagnosis").status_code == 200
    monkeypatch.setenv("FORGE_ROLE", "committee")
    assert analysis_open(client.get("/portfolio").text)

    glossary = load_glossary("config/glossary.yaml")
    page = client.get("/glossary").text
    assert all(k.replace("_", " ") in page for k in glossary) and 'href="/glossary"' in page
    a = seeded.query(Asset).filter(Asset.title.like("Low-power photonic%")).one()
    asset_page = client.get(f"/asset/{a.id}").text
    assert '<abbr class="term" title="Step 3. Interviews with named companies' in asset_page
    assert '<abbr class="term" title="Relationship from a public record' in asset_page
    assert _term({"x": 'a "quoted" <b>'}, "x", "X") == '<abbr class="term" title="a &#34;quoted&#34; &lt;b&gt;">X</abbr>'
    assert _term({}, "unknown_key") == "unknown key"
