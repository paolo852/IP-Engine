"""Company discovery beyond the graph (T28): CORDIS participants + neighbouring-patent applicants."""

from __future__ import annotations

import zipfile

import pytest

from forge.connectors.epo_ops.parser import ParsedPatent
from forge.db.models import Company, CompanyCandidate, NeedHypothesis, Relationship, RelationshipType, Track
from forge.matching.discovery import (
    DISCOVERY_MODEL,
    DiscoveryError,
    candidates_view,
    discover,
    dismiss,
    load_discovery_config,
    promote,
)
from forge.matching.repository import save_need_hypotheses
from forge.output.audit import audit_asset
from forge.streams.s1_public import PublicFundingIndex, PublicProject, read_cordis_export

from .test_assessment import _asset
from .test_opportunity import _profile

CFG = load_discovery_config()
APPS = [{"application": "Wind-turbine blade inspection", "end_customer": "wind-farm operators",
         "use_case": "find hidden defects in turbine blades",
         "industry_terms": ["blade inspection", "wind turbine maintenance"]}]


def _projects():
    return [
        PublicProject(id="101", acronym="BLADESCAN", title="Non-destructive inspection of wind turbine blades",
                      start="2022-01-01", ec_eur=3e6, scheme="HORIZON-RIA", programme="HORIZON",
                      text="wind turbine blade inspection defects maintenance drones sensors",
                      orgs=[{"id": "9001", "name": "Invented Wind Services GmbH", "country": "DE", "sme": True,
                             "role": "participant"},
                            {"id": "9002", "name": "Example Drone Inspections SRL", "country": "IT", "sme": True,
                             "role": "participant"}]),
        PublicProject(id="102", acronym="OFFSHORE-MX", title="Offshore wind maintenance",
                      start="2023-03-01", ec_eur=5e6, scheme="HORIZON-IA", programme="HORIZON",
                      text="offshore wind turbine maintenance blade inspection robots",
                      orgs=[{"id": "9001", "name": "Invented Wind Services GmbH", "country": "DE", "sme": True,
                             "role": "coordinator"}]),
        PublicProject(id="103", acronym="CELLS", title="Battery cell chemistry", start="2021-01-01", ec_eur=1e6,
                      scheme="HORIZON-RIA", programme="HORIZON", text="lithium battery cell chemistry electrolyte",
                      orgs=[{"id": "9003", "name": "Unrelated Batteries AG", "country": "DE", "sme": False,
                             "role": "participant"}]),
    ]


class FakeEPO:
    def __init__(self, patents=None, fail=False):
        self.patents, self.fail, self.queries = patents or [], fail, []

    def biblio_search(self, cql, *, limit=25):
        self.queries.append((cql, limit))
        if self.fail:
            raise RuntimeError("OPS down")
        return self.patents


PATENTS = [
    ParsedPatent(country="EP", doc_number="1", kind="A1", publication_id="EP0000001A1",
                 title="Blade defect detection", applicants=["SYNTHETIC TURBINES AG [DE]", "ROSSI MARIO [IT]"],
                 publication_date="2021-05-05"),
    ParsedPatent(country="EP", doc_number="2", kind="A1", publication_id="EP0000002A1",
                 title="Rotor blade scanner", applicants=["SYNTHETIC TURBINES AG [DE]", "EXAMPLE UNIVERSITY [IT]"]),
    ParsedPatent(country="EP", doc_number="3", kind="A1", publication_id="EP0000003A1",
                 title="Inspection drone", applicants=["Invented Wind Services GmbH"]),
    ParsedPatent(country="EP", doc_number="4", kind="A1", publication_id="EP0000004A1",
                 title="Own patent", applicants=["Synthetic University Holding Srl"]),
]


def _ready(session, **asset_kw):
    asset = _asset(session)
    asset.owners = ["Synthetic University Holding Srl"]
    session.commit()
    _profile(session, asset, apps=APPS)
    return asset


def test_cordis_reader_keeps_only_for_profit_participants_without_contact_data(tmp_path):
    z = tmp_path / "cordis.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("csv/project.csv", "id;acronym;title;startDate;ecMaxContribution;objective\n"
                                       "101;BLADESCAN;Blade inspection;2022-01-01;3000000;wind blades\n")
        zf.writestr("csv/organization.csv",
                    "projectID;organisationID;name;SME;activityType;street;city;country;contactForm;role\n"
                    "101;9001;Invented Wind Services GmbH;true;PRC;Main St 1;Bremen;DE;https://x/contact;participant\n"
                    "101;9004;Synthetic University;false;HES;Via 2;Rome;IT;;coordinator\n"
                    "999;9005;Orphan Corp;false;PRC;;;FR;;participant\n")
    [p] = read_cordis_export(str(z))
    assert p.orgs == [{"id": "9001", "name": "Invented Wind Services GmbH", "country": "DE", "sme": True,
                       "role": "participant"}]  # no street, city or contact form


def test_discover_from_both_sources_with_roles_reasons_and_links(session):
    asset = _ready(session)
    epo = FakeEPO(PATENTS)
    rep = discover(session, asset, cfg=CFG, cordis_index=PublicFundingIndex(_projects()), epo_client=epo)
    session.commit()
    cands = {c.name: c for c in session.query(CompanyCandidate).all()}
    assert set(cands) == {"Invented Wind Services GmbH", "Example Drone Inspections SRL", "SYNTHETIC TURBINES AG"}
    iws = cands["Invented Wind Services GmbH"]
    assert iws.role == "development_partner" and iws.origin == "cordis" and iws.country == "DE"
    assert {e["ref"] for e in iws.evidence} == {"cordis:project:101", "cordis:project:102", "epo:EP0000003A1"}
    assert "2 EU project(s)" in iws.reason and "also applicant" in iws.reason
    st = cands["SYNTHETIC TURBINES AG"]
    assert st.role == "producer_integrator" and st.country == "DE" and len(st.evidence) == 2
    assert st.evidence[0]["link"].startswith("https://worldwide.espacenet.com/")
    # owners, universities, private inventors and off-topic projects are never listed
    assert not {"ROSSI MARIO", "EXAMPLE UNIVERSITY", "Unrelated Batteries AG"} & set(cands)
    assert rep.found == 3 and rep.known == 0
    assert 'txt="blade inspection" or txt="wind turbine maintenance"' == epo.queries[0][0]


def test_graph_companies_are_recognised_and_ranked_first(session):
    asset = _ready(session)
    known = Company(name="Example Drone Inspections SRL", normalized_name="example drone inspections")
    session.add(known)
    session.flush()
    session.add(Relationship(company_id=known.id, type=RelationshipType.collaborative_project, source_layer=0,
                             source_ref="cordis:project:55"))
    session.commit()
    rep = discover(session, asset, cfg=CFG, cordis_index=PublicFundingIndex(_projects()))
    session.commit()
    assert rep.known == 1 and any("no EPO OPS key" in n for n in rep.notes)
    view = candidates_view(session, asset.id)
    first = view["by_app"]["Wind-turbine blade inspection"][0]
    assert first.name == "Example Drone Inspections SRL" and first.company_id == known.id
    assert view["ties"][known.id][0].source_layer == 0


def test_promote_makes_a_weak_lead_that_survives_regeneration_and_dismiss_is_remembered(session):
    asset = _ready(session)
    discover(session, asset, cfg=CFG, cordis_index=PublicFundingIndex(_projects()))
    session.commit()
    iws = session.query(CompanyCandidate).filter_by(name="Invented Wind Services GmbH").one()
    drone = session.query(CompanyCandidate).filter_by(name="Example Drone Inspections SRL").one()
    with pytest.raises(DiscoveryError, match="unknown role"):
        promote(session, iws, asset, role="friend", by="ana", cfg=CFG)
    hyp = promote(session, iws, asset, role="end_user", by="ana", cfg=CFG)
    session.commit()
    assert hyp.track == Track.customer and hyp.strength.value == "weak" and hyp.model == DISCOVERY_MODEL
    assert "to test in an interview" in hyp.hypothesised_need
    assert {e["ref"] for e in hyp.evidence} == {"cordis:project:101", "cordis:project:102"}
    with pytest.raises(DiscoveryError, match="say why"):
        dismiss(session, drone, by="ana", note="")
    dismiss(session, drone, by="ana", note="drone operator, not a buyer")
    session.commit()
    save_need_hypotheses(session, asset, [])  # a re-generation of the lists keeps a person's promotion
    session.commit()
    assert session.query(NeedHypothesis).filter_by(model=DISCOVERY_MODEL).count() == 1
    rep = discover(session, asset, cfg=CFG, cordis_index=PublicFundingIndex(_projects()))
    session.commit()
    assert rep.found == 0  # promoted and dismissed are not proposed again
    assert {c.status for c in session.query(CompanyCandidate).all()} == {"promoted", "dismissed"}
    with pytest.raises(DiscoveryError, match="already promoted"):
        promote(session, iws, asset, role="end_user", by="x", cfg=CFG)


def test_failures_and_missing_sources(session):
    asset = _asset(session)
    with pytest.raises(DiscoveryError, match="no candidate applications"):
        discover(session, asset, cfg=CFG, cordis_index=PublicFundingIndex(_projects()))
    _profile(session, asset, apps=APPS)
    with pytest.raises(DiscoveryError, match="no public source"):
        discover(session, asset, cfg=CFG)
    rep = discover(session, asset, cfg=CFG, cordis_index=PublicFundingIndex(_projects()),
                   epo_client=FakeEPO(fail=True))
    assert rep.found == 2 and any("EPO OPS search failed" in n for n in rep.notes)


def test_audit_requires_a_linked_record(session):
    asset = _ready(session)
    discover(session, asset, cfg=CFG, cordis_index=PublicFundingIndex(_projects()))
    session.commit()
    assert not [v for v in audit_asset(session, asset.id).violations if "discovered" in v]
    c = session.query(CompanyCandidate).first()
    c.evidence = []
    session.commit()
    assert [v for v in audit_asset(session, asset.id).violations if "discovered" in v]


def test_one_big_consortium_does_not_fill_the_list():
    from forge.matching.discovery import from_cordis

    big = PublicProject(id="200", acronym="BIG", title="Wind blade inspection consortium", start="2022-01-01",
                        ec_eur=1e7, scheme="", programme="", text="wind turbine blade inspection",
                        orgs=[{"name": f"Partner {i} GmbH", "country": "DE"} for i in range(10)])
    small = PublicProject(id="201", acronym="SMALL", title="Blade inspection drones", start="2023-01-01",
                          ec_eur=1e6, scheme="", programme="", text="wind turbine blade inspection drones",
                          orgs=[{"name": "Solo Drones SRL", "country": "IT"}])
    out = from_cordis(PublicFundingIndex([big, small]), APPS[0], dict(CFG["cordis"], max_per_project=3))
    names = [v["name"] for v in out.values()]
    assert len([n for n in names if n.startswith("Partner")]) == 3 and "Solo Drones SRL" in names
