"""Map of candidate results over every part of the programmes, and the partners' needs template (T43)."""

from __future__ import annotations

import io
from collections import Counter

import openpyxl
import pytest
from fastapi.testclient import TestClient

from forge import health_needs as hn
from forge import results_map as rm
from forge import screening as sc
from forge.db.base import make_session_factory
from forge.db.models import ScreeningRecord, ScreeningResult
from tests.test_screening import CFG, DEM, Web, deliv, export, org, project, rec

M = CFG["map"]
PAGE = ('<span class="c-collapse__title">Context and overall objectives</span><div class="c-article__text">We developed a sensor device in the plan.</div>'
        '<span class="c-collapse__title">Work performed from the beginning</span><div class="c-article__text">{}</div>')


def make(summary=None, outputs=(), *, title="T", objective="", scope="cross"):
    return ScreeningRecord(project_id="1", title=title, objective=objective, summary=summary, summary_url="https://s", scope=scope,
                           url="https://p", card={}, outputs=[{"title": o, "type": DEM, "url": "https://o", "kind": "output"} for o in outputs])


def names(*a, **k):
    return [(c.source, c.kind, c.quote) for c in rm.candidates(make(*a, **k), M)]


def fill(tmp, *, sensor="Prototype of the printed optical sensor for food lines"):
    export(tmp, "H2020", [project(1, title="Wearable for heart patients"), project(4, basis="H2020-EU.3.4.", title="Quieter trains"),
                          project(5, basis="H2020-EU.3.4.", end="2030-01-01"), project(6, basis="H2020-EU.3.4.", scheme="CSA"),
                          project(7, basis="H2020-EU.3.4."), project(9, basis="H2020-EU.1.1.")],
           orgs=[org(1, "UNI A"), org(4, "UNI B", country="FR"), org(5, "UNI"), org(6, "UNI"), org(7, "PROVA SRL", "PRC"), org(9, "UNI")],
           delivs=[deliv(1, "Working prototype of the wearable patch with firmware"), deliv(5, "Prototype of a very good brake sensor system")])
    export(tmp, "HORIZON", [project(8, "It could also help patients in a hospital.", basis="HORIZON.2.4", title="Optical sensing")],
           orgs=[org(8, "UNI C", country="DE")], delivs=[deliv(8, sensor)])


@pytest.fixture()
def loaded(session, tmp_path):
    fill(tmp_path)
    sc.load(session, CFG, by="t", folder=str(tmp_path), say=lambda _m: None)
    return session


def result(session, pid) -> ScreeningResult:
    return session.query(ScreeningResult).join(ScreeningResult.record).filter(ScreeningRecord.project_id == str(pid)).one()


# -- finding the candidates
def test_only_things_made_are_candidates_and_quotes_are_verbatim():
    text = ("We developed a new catalyst for biogas reforming at low temperature. The software tool will be released next year. "
            "The demonstrator was not implemented for the tunnel in question. Three workshops were delivered on the new sensor device. "
            "The reduced models of the new composite materials were developed in\n1. Another task. The consortium met twice and discussed the progress of the activities.")
    got = names(text)
    assert got == [("summary", "material", "We developed a new catalyst for biogas reforming at low temperature.")]
    assert got[0][2] in text


def test_the_plan_is_never_a_source():
    assert names(objective="We developed a new sensor device for hospitals and validated it.") == []


def test_reports_and_too_short_deliverables_are_left_out():
    assert names(outputs=["Policy brief month 6", "Literature review on sensor devices for trains", "Prototype", "Results of the validation in Ecovat",
                          "Analysis of the sensor devices used in each demonstration site"]) == []
    assert len(names(outputs=["Prototype of the printed optical sensor for food lines"])) == 1


def test_versions_of_the_same_thing_are_one_result():
    got = rm.candidates(make(outputs=["First version of the web tool for soil health advice", "Final version of the web tool for soil health advice",
                                      "Robotic arm demonstrator for vineyard pruning tasks"]), M)
    assert len(got) == 2 and [a["quote"] for a in got[0].also] == ["Final version of the web tool for soil health advice"]


def test_a_trl_is_only_quoted_never_estimated():
    assert rm.reported_trl(make("A prototype was built and tested in the field.")) is None
    t = rm.reported_trl(make("The sensor moved from TRL 3 to TRL 5 in the field.", objective="We will reach TRL 7."))
    assert (t["level"], t["planned"]) == (5, False) and "TRL 5" in t["quote"]
    t = rm.reported_trl(make(objective="We will reach TRL 6-7 at the end."))
    assert (t["level"], t["planned"]) == (7, True)
    assert rm.reported_trl(make("The control TRLX 5 and TRL 45 units.")) is None


def test_health_use_needs_health_words():
    def key(**k):
        return rm.health_link(make(**k), M)["key"]

    assert key(objective="Better soil health and structural health monitoring of bridges, with health and safety training.") == "none"
    assert key(objective="It mentions one patient.") == "none"
    assert key(title="Transducer for medical ultrasound") == "possible"
    link = rm.health_link(make(objective="The sensor could monitor wounds. Hospital staff would use it."), M)
    assert link["key"] == "possible" and all(e["quote"] in "The sensor could monitor wounds. Hospital staff would use it." for e in link["evidence"])
    assert key(scope="health") == "project" and key(scope="other") == "possible"


def test_clusters_come_from_the_legal_basis():
    assert rm.cluster_of("HORIZON.2.4.7", M) == "he4" and rm.cluster_of("H2020-EU.3.1.1.", M) == "sc1"
    assert rm.cluster_of("H2020-EU.3.", M) == "sc" and rm.cluster_of("HORIZON.1.1", M) == ""


# -- loading every part
def test_other_parts_are_loaded_only_when_they_pass_the_rules(loaded):
    got = {r.project_id: (r.scope, r.cluster, r.health_link) for r in loaded.query(ScreeningRecord)}
    assert got == {"1": ("health", "sc1", "project"), "4": ("cross", "sc4", "none"), "8": ("cross", "he4", "possible")}
    counts = sc.last_load(loaded).counts
    assert counts["H2020"]["cross"] == 1 and counts["H2020"]["cross_no_public_owner"] == 1 and counts["HORIZON"]["cross"] == 1


def test_the_health_screening_is_not_flooded(loaded):
    assert [r.project_id for r in loaded.scalars(sc.query(CFG, view="all"))] == ["1"]
    assert dict((a, b) for a, b, _ in sc.funnel(loaded, CFG))["To screen"] == 1
    assert sc.draw_audit(loaded, CFG) == 1
    assert sc.count(loaded, sc.query(CFG, area="all")) == 3


def test_overview_adds_up(loaded):
    ov = rm.overview(loaded, M)
    assert (ov["total"]["projects"], ov["total"]["with_result"], ov["total"]["results"], ov["total"]["health_results"], ov["total"]["unread"]) == (3, 2, 2, 2, 3)
    assert [r["key"] for r in ov["rows"]] == ["he4", "sc1", "sc4"]


def test_a_reload_keeps_answers_and_drops_the_rest(loaded, tmp_path):
    rm.review(loaded, result(loaded, 8), M, by="ada", verdict="real", name="Optical sensor")
    loaded.commit()
    fill(tmp_path, sensor="Robotic arm demonstrator for vineyard pruning tasks")
    sc.load(loaded, CFG, by="t", folder=str(tmp_path), say=lambda _m: None)
    got = {r.quote[:7]: r for r in rec(loaded, 8).results}
    assert set(got) == {"Prototy", "Robotic"}
    assert got["Prototy"].name == "Optical sensor" and not got["Prototy"].current and got["Robotic"].current
    assert result(loaded, 1).verdict is None  # untouched ones are simply redrawn


def test_summaries_are_read_health_first_and_not_asked_twice(loaded):
    asked = []

    class Site(Web):
        def request(self, method, url, **k):
            asked.append(url.split("/")[-2])
            return super().request(method, url, **k)

    quiet = {"by": "t", "say": lambda _m: None, "sleep": lambda _s: None}
    site = Site(body=PAGE.format("We built and validated a new brake sensor device for freight trains."))
    assert sc.read_pending(loaded, CFG, site, area="all", limit=2, **quiet) == {"read": 2, "none": 0, "pending": 2}
    assert asked == ["1", "4"]
    assert "brake sensor" in result(loaded, 4).quote and result(loaded, 4).source == "summary"
    assert sc.read_pending(loaded, CFG, Site(404), area="all", limit=9, **quiet)["none"] == 1
    assert sc.read_pending(loaded, CFG, site, area="all", limit=9, **quiet)["pending"] == 0  # looked up already


def test_a_failed_read_is_tried_again(loaded):
    quiet = {"by": "t", "say": lambda _m: None, "sleep": lambda _s: None}
    assert sc.read_pending(loaded, CFG, Web(503), area="all", limit=9, **quiet)["none"] == 3
    assert sc.read_pending(loaded, CFG, Web(fail=True), area="all", limit=9, **quiet)["pending"] == 3


# -- people
def test_answers_and_results_added_by_hand(loaded):
    r = result(loaded, 8)
    for kw, why in (({"verdict": "x"}, "usable"), ({"verdict": "not"}, "say why")):
        with pytest.raises(sc.ScreeningError, match=why):
            rm.review(loaded, r, M, by="ada", **kw)
    rm.review(loaded, r, M, by="ada", verdict="not", reason="vague")
    assert sc.count(loaded, rm.query(M)) == 1 and sc.count(loaded, rm.query(M, view="not")) == 1
    p = rec(loaded, 4)
    for kw, why in (({"name": "x", "kind": "device", "url": "https://a"}, "few words"), ({"name": "a b c", "kind": "z", "url": "https://a"}, "kind"),
                    ({"name": "a b c", "kind": "device", "url": "javascript:1"}, "https")):
        with pytest.raises(sc.ScreeningError, match=why):
            rm.add_by_hand(loaded, p, M, by="ada", **kw)
    rm.add_by_hand(loaded, p, M, by="ada", name="Silent brake block", kind="device", url="https://x.eu/a")
    sc.refresh(p, CFG)
    assert [(x.source, x.verdict, x.reviewed_by) for x in p.results] == [("person", "real", "ada")]


def test_check_sample(loaded):
    assert rm.draw_sample(loaded, M) == 2
    rm.review(loaded, result(loaded, 1), M, by="ada", verdict="real")
    rep = rm.sample_report(loaded, M)
    assert (rep["size"], rep["done"], rep["real"].text()) [:2] == (2, 1) and rep["real"].text().startswith("1/1")
    with pytest.raises(sc.ScreeningError, match="can no longer change"):
        rm.draw_sample(loaded, M)


@pytest.mark.parametrize("f,ids", [({"cluster": "he4"}, ["8"]), ({"health": "any"}, ["1", "8"]), ({"health": "project"}, ["1"]), ({"q": "optical 100%"}, []),
                                   ({"q": "optical"}, ["8"]), ({"country": "DE"}, ["8"]), ({"maturity": "prototype"}, ["1", "8"]), ({"source": "summary"}, [])])
def test_filters(loaded, f, ids):
    assert [r.record.project_id for r in loaded.scalars(rm.ordered(rm.query(M, **f)))] == ids


def test_excel_has_sources_and_no_live_formulas(loaded):
    rm.review(loaded, result(loaded, 8), M, by="ada", verdict="real", name="=1+1 sensor")
    wb = openpyxl.load_workbook(io.BytesIO(rm.to_excel(loaded, rm.query(M), M, owner_types=CFG["set_aside"]["owner_types"])))
    rows = list(wb["Results"].iter_rows(values_only=True))
    got = [dict(zip(rows[0], r)) for r in rows[1:]]
    assert len(got) == 2 and all(r["Source link"].startswith("https://") and r["CORDIS"] for r in got)
    s = next(r for r in got if r["Project"] == "ACR8")
    assert s["Result"] == "'=1+1 sensor" and s["Source text"].startswith("Prototype") and s["Public and research partners"] == "UNI C (DE)"
    assert "not a ranking" in " ".join(str(r[0]) for r in wb["Read me"].iter_rows(values_only=True))


def test_pages(loaded, monkeypatch):
    from forge.web import create_app

    monkeypatch.setenv("FORGE_ROLE", "admin")
    web = TestClient(create_app(session_factory=make_session_factory(loaded.get_bind())))
    page = web.get("/results").text
    assert "Prototype of the printed optical sensor" in page and "not a ranking" in page and "3 public summaries have not been read" in page
    assert web.get("/results?view=zzz&kind=zzz&maturity=zzz&health=zzz&page=99").status_code == 200
    key = result(loaded, 8).key
    card = web.get(f"/screening/8?result={key}").text
    assert "Results found" in card and "Why a health use is possible" in card
    r = web.post(f"/results/8/{key}/review", data={"verdict": "not"}, follow_redirects=False)
    assert "say%20why" in r.headers["location"]
    web.post("/results/sample")
    r = web.post(f"/results/8/{key}/review", data={"verdict": "real", "name": "<b>Sensor"}, follow_redirects=False)
    assert "/screening/1?result=" in r.headers["location"]
    assert "&lt;b&gt;Sensor" in web.get("/results").text and "Usable results" in web.get("/results?view=sample").text
    assert "Result added" in web.post("/results/4/add", data={"name": "Silent brake block", "kind": "device", "url": "https://x.eu"}).text
    assert web.post("/results/999/add", data={"name": "a b c", "kind": "device", "url": "https://x.eu"}).status_code == 404
    assert web.post("/results/8/zzz/review", data={"verdict": "real"}).status_code == 404
    for url in ("/results.xlsx?health=any", "/health-needs-template.xlsx"):
        assert openpyxl.load_workbook(io.BytesIO(web.get(url).content)).sheetnames[0] == "Read me"
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    assert web.post("/results/sample").status_code == 403 and "Is it a usable result?" not in web.get("/screening/8").text


def test_cli_writes_the_map_and_an_old_load_is_repeated(loaded, session, tmp_path, monkeypatch, capsys):
    from forge import cli

    monkeypatch.setenv("FORGE_ROLE", "admin")
    monkeypatch.setenv("FORGE_DATABASE_URL", loaded.get_bind().url.render_as_string(hide_password=False))
    out = tmp_path / "map.xlsx"
    assert cli.main(["screening", "map", "--out", str(out)]) == 0 and out.stat().st_size > 5000
    assert cli.main(["screening", "load", "--if-empty", "--folder", str(tmp_path)]) == 0
    assert "already loaded" in capsys.readouterr().out
    ld = sc.last_load(loaded)
    ld.counts = {k: {a: b for a, b in v.items() if a != "cross"} for k, v in ld.counts.items()}  # a load made before T43
    loaded.commit()
    assert cli.main(["screening", "load", "--if-empty", "--folder", str(tmp_path)]) == 0
    assert "updated" in capsys.readouterr().out


# -- the partners' template
def test_template_matches_the_config():
    cfg = hn.load_needs_config()
    wb = openpyxl.load_workbook(io.BytesIO(hn.build_template(cfg)))
    ws = wb["Needs"]
    keys = [c.value for c in ws[2]][1:]
    assert keys == [f["key"] for f in cfg["fields"]] and ws.row_dimensions[2].hidden
    lists = [f for f in cfg["fields"] if f.get("list")]
    dvs = [d for d in ws.data_validations.dataValidation if d.type == "list"]
    assert len(dvs) == len(lists)
    for f, d in zip(lists, dvs):  # each drop-down shows exactly its own values
        cells = wb["Lists"][d.formula1.split("!")[1].replace("$", "")]
        assert [c[0].value for c in cells] == list(hn.options(f, cfg).values())
    assert not any(w in f["title"].lower() for f in cfg["fields"] for w in ("e-mail", "phone", "contact"))
    assert "nvented" in wb["Example"].cell(4, 2).value
    assert Counter(f["level"] for f in cfg["fields"])["required"] == 11


def test_a_broken_needs_config_is_refused(tmp_path):
    text = open("config/health_needs.yaml", encoding="utf-8").read()
    bad = tmp_path / "n.yaml"
    bad.write_text(text.replace("  users: Radiographers\n", ""), encoding="utf-8")
    with pytest.raises(sc.ScreeningError, match="example"):
        hn.load_needs_config(str(bad))
