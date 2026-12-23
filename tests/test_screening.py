"""Bulk screening of EU health projects (T41): reading the exports, Result Cards, triage, audit."""

from __future__ import annotations

import copy
import zipfile
from collections import Counter
from datetime import date

import pytest
from fastapi.testclient import TestClient

from forge import screening as sc
from forge.connectors.http import HttpError, HttpResponse
from forge.db.base import make_session_factory
from forge.db.models import Asset, ScreeningLoad, ScreeningRecord

CFG = sc.load_screening_config()
TODAY = date(2026, 12, 22)
P_HEAD = ("id;acronym;status;title;startDate;endDate;terminationDate;totalCost;ecMaxContribution;topics;ecSignatureDate;frameworkProgramme;"
          "masterCall;subCall;fundingScheme;nature;objective;contentUpdateDate;rcn;grantDoi;keywords;Human-validated;legalBasis")
O_HEAD = ("projectID;projectAcronym;organisationID;vatNumber;name;shortName;SME;activityType;street;postCode;city;country;nutsCode;geolocation;"
          "organizationURL;contactForm;contentUpdateDate;rcn;order;role;ecContribution;netEcContribution;totalCost;endOfParticipation;active")
D_HEAD = "deliverableType;description;url;projectID;projectAcronym;contentUpdateDate;rcn;collection"
DEM = "Demonstrators, pilots, prototypes"


def project(pid, objective="Plain text.", *, scheme="RIA", end="2022-12-31", basis="H2020-EU.3.1.", title="A title", kw="a, b"):
    return (f'{pid};ACR{pid};CLOSED;{title};2018-01-01;{end};;1;1;TOPIC-1;2017-12-01;H2020;C;C;{scheme};;{objective};'
            f'2022-01-01 10:00:00;9;10.3030/{pid};{kw};false;{basis}')


def org(pid, name, kind="HES", role="participant", country="IT"):
    return f"{pid};A;1;;{name};;false;{kind};Via Roma 1;00100;Roma;{country};ITI43;;;https://x/contact;2022-01-01 10:00:00;1;1;{role};1;1;1;false;"


def deliv(pid, text, kind=DEM):
    return f"{kind};{text};https://ec.europa.eu/doc/{pid};{pid};A;2022-01-01 10:00:00;1;Project deliverable"


def export(tmp, code, projects, orgs=(), delivs=(), voc=(), legal=()):
    prog = next(p for p in CFG["programmes"] if p["code"] == code)
    parts = {"project.csv": [P_HEAD, *projects], "organization.csv": [O_HEAD, *orgs],
             "topics.csv": ["topic;title;projectID", *[f"T;Topic title;{p.split(';')[0]}" for p in projects]],
             "legalBasis.csv": ["legalBasis;title;uniqueProgrammePart;projectID", *legal],
             "euroSciVoc.csv": ["euroSciVocCode;euroSciVocPath;euroSciVocTitle;euroSciVocDescription;projectID", *voc]}
    for url, files in ((prog["projects_url"], parts), (prog["deliverables_url"], {"projectDeliverables.csv": [D_HEAD, *delivs]})):
        with zipfile.ZipFile(tmp / url.rsplit("/", 1)[-1], "w") as z:
            for name, lines in files.items():
                z.writestr(name, "\ufeff" + "\n".join(lines) + "\n")


def fill(tmp):
    export(tmp, "H2020", [
        project(1, "We will build a wearable. (a) one; (b) two; and test it in a clinical trial.", title="Wearable for heart patients"),
        project(2, scheme="CSA"), project(3, end="2030-01-01"), project(4, basis="H2020-EU.3.4."), project(5, basis="H2020-EU.3.2."),
        project(6, basis="H2020-EU.1.1."), project(7)],
        orgs=[org(1, "UNIVERSITA DI PROVA", role="coordinator"), org(1, "OSPEDALE DI PROVA", "PUB"), org(2, "UNI"), org(3, "UNI"),
              org(4, "UNI"), org(7, "PROVA SRL", "PRC")],
        delivs=[deliv(1, "Prototype of the wearable"), deliv(1, "Project website", "Websites, patent fillings, videos etc."),
                deliv(1, "Data management plan", "Data Management Plan"), "broken;row"],
        voc=["/1;medical and health sciences/clinical medicine/cardiology;cardiology;;4", "/2;agricultural sciences;farming;;5",
             "/1;medical and health sciences/clinical medicine/cardiology;cardiology;;6"])
    export(tmp, "HORIZON", [project(8, basis="HORIZON.2.1"), project(9, basis="HORIZON.1.1")], orgs=[org(8, "UNI", country="FR")])


@pytest.fixture()
def loaded(session, tmp_path):
    fill(tmp_path)
    sc.load(session, CFG, by="t", folder=str(tmp_path), say=lambda _m: None)
    return session


def rec(session, pid) -> ScreeningRecord:
    return session.query(ScreeningRecord).filter_by(project_id=str(pid)).one()


def make(objective="", *, title="T", summary=None, outputs=(), partners=()):
    r = ScreeningRecord(project_id="1", title=title, objective=objective, summary=summary, url="https://cordis.europa.eu/project/id/1",
                        outputs=[{"title": o, "type": DEM, "url": "", "kind": "output"} for o in outputs],
                        partners=[{"name": n, "type": "PUB", "role": "participant", "country": "IT", "hospital": sc.is_hospital(n, CFG)}
                                  for n in partners])
    r.card = sc.build_card(r, CFG)
    return r


# -- reading the exports
def test_rows_split_by_an_unprotected_semicolon_are_put_back(tmp_path):
    fill(tmp_path)
    bad = Counter()
    z = str(tmp_path / "cordis-h2020projects-csv.zip")
    first = next(iter(sc.rows(z, "project.csv", bad=bad)))
    assert first["objective"] == "We will build a wearable. (a) one; (b) two; and test it in a clinical trial."
    assert first["legalBasis"] == "H2020-EU.3.1." and bad["repaired"] == 1
    header = P_HEAD.split(";")
    both = project(1, "x; y", kw="k1; k2").split(";")
    fixed = dict(zip(header, sc._repair(both, header)))
    assert fixed["objective"] == "x; y" and fixed["keywords"] == "k1;  k2" and fixed["legalBasis"] == "H2020-EU.3.1."
    assert sc._repair(["1"] * 30, header) is None  # no way to tell: not guessed


def test_scope_and_set_aside(loaded):
    got = {r.project_id: r for r in loaded.query(ScreeningRecord)}
    # 5 is farming, 6 and 9 are outside the two pillars (even with a medical field)
    assert set(got) == {"1", "2", "3", "4", "7", "8"}
    assert got["4"].scope == "other" and got["1"].scope == "health"
    assert got["1"].set_aside == [] and got["1"].topic_title == "Topic title"
    assert "coordination" in got["2"].set_aside[0] and "still running" in got["3"].set_aside[0]
    assert "no university" in got["7"].set_aside[0]
    counts = loaded.query(ScreeningLoad).one().counts
    assert counts["H2020"]["unreadable_rows"] == 1 and counts["H2020"]["projects_read"] == 7
    f = {label: n for label, n, _ in sc.funnel(loaded, CFG)}
    assert (f["Projects read"], f["Health"], f["To screen"], f["With a delivered output"]) == (9, 6, 3, 1)


def test_no_contact_details_are_stored(loaded):
    p = rec(loaded, 1).partners[0]
    assert set(p) == {"name", "type", "role", "country", "nuts", "hospital"}


def test_missing_file_is_named(session, tmp_path):
    with pytest.raises(sc.ScreeningError, match="cordis-h2020projects-csv.zip"):
        sc.load(session, CFG, by="t", folder=str(tmp_path))
    with pytest.raises(sc.ScreeningError, match="not a CORDIS address"):
        sc._download("https://example.org/x.zip")


# -- the card
def test_every_quote_is_in_its_source(loaded):
    r = rec(loaded, 1)
    texts = {"title": [r.title], "objective": [r.objective], "output": [o["title"] for o in r.outputs],
             "partners": [f"{p['name']} ({p['country']})" for p in r.partners]}
    ev = [e for t in r.card["types"] for e in t["evidence"]] + r.card["clinical"]["evidence"]
    assert ev and all(any(e["quote"] in t for t in texts[e["source"]]) for e in ev)
    assert r.result_type == "medtech" and r.card["types"][0]["confidence"] == "medium"
    assert [o["title"] for o in r.outputs] == ["Prototype of the wearable"]


def test_plan_is_low_and_two_strong_sources_are_high():
    assert make("New vaccines and a monoclonal antibody.").card["types"][0]["confidence"] == "low"
    c = make(summary="The vaccine was produced.", outputs=["Vaccine lot"]).card
    assert c["types"][0]["key"] == "therapy" and c["types"][0]["confidence"] == "high"
    assert make("It mentions one algorithm.").card["types"] == []  # one passing mention proposes nothing


def test_long_quotes_stay_verbatim():
    text = "word " * 200 + "a vaccine here " + "word " * 200
    q = sc.quote_around(text, text.index("vaccine"), text.index("vaccine") + 7, 120)
    assert q in text and "vaccine" in q and len(q) <= 130


def test_clinical_levels():
    assert make("No clinical trial is planned.").card["clinical"]["level"] == 0
    assert make("Patients need it.").card["clinical"]["level"] == 1
    assert make(partners=["AARHUS UNIVERSITETSHOSPITAL"]).card["clinical"]["level"] == 2
    assert make("A clinical trial is planned.").card["clinical"] ["level"] == 3
    # use in a clinic counts only when delivered or reported; project phases are not clinical phases
    assert make("It will be implemented in hospitals.").card["clinical"]["level"] == 0
    assert make(summary="It was implemented in hospitals.").card["clinical"]["level"] == 4
    assert make(outputs=["Results of phase 2 of the project"]).card["clinical"]["level"] == 0


def test_hospital_names():
    yes = ["UNIVERSITÄTSKLINIKUM BONN", "Hôpitaux Universitaires", "FONDAZIONE IRCCS X", "ACADEMISCH ZIEKENHUIS LEIDEN", "AMSTERDAM UMC"]
    no = ["HOSPITALITY SERVICES LTD", "ECRIN CLINICAL RESEARCH NETWORK", "UNIVERSITA DI PISA"]
    assert all(sc.is_hospital(n, CFG) for n in yes) and not any(sc.is_hospital(n, CFG) for n in no)


def test_patent_search_is_not_a_patent():
    assert make(summary="Report with patent search results.").card["exploitation"] == []
    c = make("New vaccines, a gene therapy.", summary="A patent application was filed.").card
    assert c["exploitation"][0]["key"] == "patent" and c["route"]["key"] == "ip_clarification"


def test_route_rules_never_propose_a_challenge():
    base = dict(title="Vaccines", outputs=["Vaccine lot"])
    assert make(title="Vaccines").card["route"]["key"] == "clarify_result"
    assert make(**base).card["route"]["key"] == "site_brokerage"
    assert make(**base, partners=["OSPEDALE X"]).card["route"]["key"] == "self_sourced"


def test_the_card_never_states_trl_owner_or_eligibility():
    c = make("At TRL 6, new medical devices with an implant.", outputs=["Implant prototype"], partners=["OSPEDALE X"]).card
    assert "trl" not in {k.lower() for k in c} and any("CORDIS does not say" in q for q in c["questions"])
    assert "level" in c["clinical"] and c["clinical"]["level"] <= CFG["engine_max_level"] < max(CFG["clinical_levels"])


def test_top_level_is_reserved_to_people(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text(open("config/screening.yaml", encoding="utf-8").read().replace("engine_max_level: 4", "engine_max_level: 5"), encoding="utf-8")
    with pytest.raises(sc.ScreeningError, match="only a person"):
        sc.load_screening_config(str(p))


# -- the public summary
def page(done="The vaccine was tested in a first-in-human study."):
    sec = '<span class="c-collapse__title" id="x">{}</span></div><div class="c-collapse__content"><div class="c-article__text">{}</div></div>'
    return "<div>" + sec.format("Summary of the context and overall objectives of the project", "We want a gene therapy.") + sec.format(
        "Work performed from the beginning of the project and main results achieved so far", done + "<br />Two &amp; <div>more</div> lines.") + sec.format(
        "Progress beyond the state of the art and expected potential impact", "A patent will be filed.") + "</div>"


class Web:
    def __init__(self, status=200, body="", fail=False):
        self.status, self.body, self.fail, self.calls = status, body, fail, []

    def request(self, method, url, *, headers=None, data=None, timeout=30.0):
        self.calls.append((method, url, headers, data))
        if self.fail:
            raise HttpError("down")
        return HttpResponse(self.status, {}, self.body.encode())


def test_only_the_work_done_is_read(loaded):
    text = sc.parse_report(page())
    assert text == "The vaccine was tested in a first-in-human study. Two & more lines."
    r, web = rec(loaded, 8), Web(body=page())
    assert r.clinical_level == 0
    sc.read_summary(loaded, r, CFG, web, by="t")
    assert web.calls == [("GET", "https://cordis.europa.eu/project/id/8/reporting", None, None)]
    assert r.clinical_level == 3 and r.result_type == "therapy" and "patent" not in r.summary
    assert "What was achieved?" not in r.card["questions"][0]


def test_summary_errors_and_batch(loaded):
    r = rec(loaded, 1)
    for web, why in ((Web(404), "no public summary"), (Web(503), "answered 503"), (Web(body="<p>x</p>"), "no public summary")):
        with pytest.raises(sc.ScreeningError, match=why):
            sc.read_summary(loaded, r, CFG, web, by="t")
    waits = []
    out = sc.read_many(loaded, [r, rec(loaded, 8)], CFG, Web(fail=True), by="t", say=lambda _m: None, sleep=waits.append)
    assert out == {"read": 0, "none": 2, "failed": 2} and waits == [CFG["summary"]["pause_seconds"]] and r.summary is None


# -- people
def test_review_rules(loaded):
    r = rec(loaded, 1)
    for kw, why in (({"triage": "x"}, "choose keep"), ({"triage": "exclude"}, "say why"), ({"triage": "keep", "next_action": "a"}, "route"),
                    ({"triage": "doubt"}, "next action"), ({"triage": "doubt", "next_action": "a", "link": "javascript:alert(1)"}, "https"),
                    ({"triage": "doubt", "next_action": "a", "person_level": "9"}, "clinical level")):
        with pytest.raises(sc.ScreeningError, match=why):
            sc.review(loaded, r, CFG, by="t", **kw)
    assert r.triage is None
    sc.review(loaded, r, CFG, by="t", triage="keep", route="self_sourced", next_action="Call the TTO", person_level="5")
    assert r.person_level == 5 and r.engine_at_review == {"type": "medtech", "level": 3} and r.history[-1]["by"] == "t"


def test_reload_keeps_what_people_wrote(loaded, tmp_path):
    r = rec(loaded, 1)
    sc.read_summary(loaded, r, CFG, Web(body=page()), by="t")
    sc.review(loaded, r, CFG, by="t", triage="keep", route="challenge", next_action="n")
    loaded.commit()
    rep = sc.load(loaded, CFG, by="t", folder=str(tmp_path), say=lambda _m: None)
    r = rec(loaded, 1)
    assert (rep.added, rep.updated) == (0, 6) and r.triage == "keep" and r.route == "challenge" and "first-in-human" in r.summary
    assert r.card["clinical"]["confidence"] == "medium"


def test_promote_opens_a_grounded_asset_without_an_owner(loaded):
    r = rec(loaded, 1)
    with pytest.raises(sc.ScreeningError, match="keep the project first"):
        sc.promote(loaded, r, by="t")
    sc.review(loaded, r, CFG, by="t", triage="keep", route="self_sourced", next_action="n")
    a = sc.promote(loaded, r, by="t")
    assert a.owners is None and a.key_dates == {"end_date": "2022-12-31"} and a.title == "Wearable for heart patients"
    notes = {p.field_name: p.note for p in a.provenance}
    assert "not what it achieved" in notes["abstract"]
    with pytest.raises(sc.ScreeningError, match="already"):
        sc.promote(loaded, rec(loaded, 1), by="t")


def test_audit_sample(loaded):
    cfg = copy.deepcopy(CFG)
    cfg["audit"]["size"] = 2
    assert sc.draw_audit(loaded, cfg) == 2
    first = {r.project_id for r in loaded.scalars(sc.query(cfg, view="audit"))}
    assert sc.draw_audit(loaded, cfg) == 2 and first == {r.project_id for r in loaded.scalars(sc.query(cfg, view="audit"))}
    assert first <= {"1", "4", "8"}  # never from what the rules set aside
    one, two = (rec(loaded, p) for p in sorted(first))
    with pytest.raises(sc.ScreeningError, match="audit sample"):
        sc.review(loaded, one, cfg, by="t", triage="exclude", reason="premature")
    sc.review(loaded, one, cfg, by="t", triage="exclude", reason="premature", person_type=one.result_type or "none",
              person_level=str(one.clinical_level))
    sc.review(loaded, two, cfg, by="t", triage="keep", route="referral", next_action="n", person_type="data_tool", person_level="5")
    # a later redraw does not change the agreement measured at the review
    before = sc.audit_report(loaded, cfg)
    sc.read_summary(loaded, one, cfg, Web(body=page()), by="t")
    rep = sc.audit_report(loaded, cfg)
    assert (rep["done"], rep["kept"].k, rep["type"].k, rep["level"].k) == (2, 1, 1, 1) and rep["type"] == before["type"]
    assert rep["reasons"] == [("Too early", 1)]
    with pytest.raises(sc.ScreeningError, match="has started"):
        sc.draw_audit(loaded, cfg)


def test_filters_and_csv(loaded):
    def ids(**f):
        return [r.project_id for r in loaded.scalars(sc.query(CFG, **f))]

    assert ids(q="wearable heart") == ["1"] and ids(q="100%") == [] and ids(country="FR") == ["8"]
    assert ids(result_type="medtech") == ["1"] and set(ids(result_type="none")) == {"4", "8"}
    assert ids(level="3") == ["1"] and ids(level="x") and ids(route="self_sourced") == ["1"] and set(ids(view="aside")) == {"2", "3", "7"}
    r = rec(loaded, 1)
    r.note = "=HYPERLINK(1)"
    out = sc.to_csv([r], CFG)
    assert "'=HYPERLINK(1)" in out and ",'," not in out and "Medical device or equipment" in out and "OSPEDALE DI PROVA (IT)" in out


# -- web and demo
def client(session, monkeypatch, role="admin"):
    from forge.web import create_app

    monkeypatch.setenv("FORGE_ROLE", role)
    return TestClient(create_app(session_factory=make_session_factory(session.get_bind())), follow_redirects=False)


def test_pages(loaded, monkeypatch):
    c = client(loaded, monkeypatch)
    page_ = c.get("/screening").text
    assert "ACR1" in page_ and "ACR2" not in page_ and "not a ranking" in page_
    assert "ACR2" in c.get("/screening?view=aside").text and "No project matches" in c.get("/screening?q=zzz").text
    assert c.get("/screening?view=bad&level=%27&page=99").status_code == 200
    card = c.get("/screening/1").text
    assert "Prototype of the wearable" in card and "Read the public summary" in card and "CC BY 4.0" in card
    assert c.get("/screening/nope").status_code == 404 and c.post("/screening/1/nope").status_code == 404
    assert "error=" in c.post("/screening/1/review", data={"triage": "keep"}).headers["location"]
    ok = c.post("/screening/1/review", data={"triage": "keep", "route": "self_sourced", "next_action": "Ask <b>"})
    assert "note=" in ok.headers["location"] and "Ask &lt;b&gt;" in c.get("/screening/1").text
    where = c.post("/screening/1/promote").headers["location"]
    assert where.startswith("/asset/") and c.get(where).status_code == 200
    assert "drawn" in c.post("/screening/audit").headers["location"] or loaded.query(Asset).count() == 1
    assert "Audit sample" in c.get("/screening?view=audit").text
    csv_ = c.get("/screening.csv?view=keep")
    assert csv_.text.count("https://cordis.europa.eu/project/id/") == 1 and "attachment" in csv_.headers["content-disposition"]


def test_permissions(loaded, monkeypatch):
    c = client(loaded, monkeypatch, "viewer")
    assert c.get("/screening/1").status_code == 200 and "Your triage" in c.get("/screening/1").text
    assert c.post("/screening/1/review", data={"triage": "keep"}).status_code == 403
    assert c.post("/screening/audit").status_code == 403
    assert client(loaded, monkeypatch, "partner").get("/screening").status_code == 403


def test_demo_examples_leave_with_the_first_real_load(session, tmp_path, monkeypatch):
    from forge.seed import _seed_screening

    _seed_screening(session)
    _seed_screening(session)
    assert session.query(ScreeningRecord).count() == 4
    r = rec(session, "SYN-0001")
    assert r.synthetic and r.card["route"]["key"] == "ip_clarification" and r.clinical_level == 3
    c = client(session, monkeypatch)
    assert "invented examples" in c.get("/screening").text and "Read the public summary" not in c.get("/screening/SYN-0002").text
    assert "invented" in c.post("/screening/SYN-0002/read").headers["location"]
    fill(tmp_path)
    sc.load(session, CFG, by="t", folder=str(tmp_path), say=lambda _m: None)
    assert session.query(ScreeningRecord).filter_by(synthetic=True).count() == 0
    _seed_screening(session)
    assert session.query(ScreeningRecord).filter_by(synthetic=True).count() == 0


def test_cli(session, tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace as NS

    from forge.cli import cmd_screening

    fill(tmp_path)
    assert cmd_screening(NS(action="load", folder=str(tmp_path), if_empty=True), session) == 0
    assert cmd_screening(NS(action="load", folder="/nowhere", if_empty=True), session) == 0
    assert "already loaded" in capsys.readouterr().out
    assert cmd_screening(NS(action="load", folder="/nowhere", if_empty=False), session) == 1
    out = tmp_path / "x.csv"
    assert cmd_screening(NS(action="export", out=str(out), view="candidates"), session) == 0
    assert out.read_text(encoding="utf-8-sig").count("\n") == 4
