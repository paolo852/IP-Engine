"""Pages of the screened projects on the EU result platforms (T42)."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace as NS

import pytest

from forge import screening as sc
from forge import screening_listings as sl
from forge.connectors.http import HttpError, HttpResponse
from forge.db.models import ScreeningRecord

from tests.test_screening import CFG, client, fill, loaded, rec  # noqa: F401 - `loaded` is a fixture

RADAR = "https://innovation-radar.ec.europa.eu/innovation/12"


def item(rid, pid, *, market="false", radar="no", level=None, **extra):
    meta = {"id": [str(rid)], "projectId": [str(pid)], "isMarketInnovation": [market], "isRadar": [radar],
            "innovationRadar": [level] if level else [], "reviewDateIR": ["1761519600000"] if level else [],
            "publicationDate": ["2026-06-18T08:30:24.000+0000"], **extra}
    return {"reference": f"{rid}en", "metadata": meta, "summary": "SECRET TEXT", "content": "SECRET TEXT"}


class Portal:
    def __init__(self, items, *, status=200, total=None, body=None, boom=None):
        self.items, self.status, self.total, self.body, self.boom, self.calls = items, status, total, body, boom, []

    def request(self, method, url, *, headers=None, data=None, timeout=30.0):
        self.calls.append((method, url, data.decode()))
        if self.boom:
            raise self.boom
        page = int(url.rsplit("pageNumber=", 1)[1])
        out = {"totalResults": len(self.items) if self.total is None else self.total, "results": self.items[(page - 1) * 2:page * 2]}
        return HttpResponse(self.status, {}, self.body if self.body is not None else json.dumps(out).encode())


@pytest.fixture()
def cfg():
    c = copy.deepcopy(CFG)
    c["listings"]["page_size"] = 2
    return c


def run(session, cfg, items, **kw):
    p = Portal(items, **kw)
    return sl.update_listings(session, cfg, p, sleep=lambda _s: None), p


FOUND = [item(10, 1234, market="true"), item(11, 1001), item(12, 1001, market="true", radar="yes", level="2"),
         item(13, 1008, radar="noShow", level="1"), item(14, "bad")]


@pytest.fixture()
def real_ids(loaded):  # noqa: F811
    for r in loaded.query(ScreeningRecord):
        r.project_id = f"100{r.project_id}"
    loaded.commit()
    return loaded


def test_pages_are_matched_by_project_number(real_ids, cfg):
    got, portal = run(real_ids, cfg, FOUND)
    assert got == {"published": 5, "projects": 3, "matched": 2, "changed": 2} and len(portal.calls) == 3
    pages = {e["platform"]: e for e in rec(real_ids, 1001).listings}
    assert pages["hrp"]["url"].endswith("/horizon-results-platform/11") and "radar" not in pages["hrp"]
    assert pages["euip"]["url"] == "https://euip.sbo.services.ec.europa.eu/innovations/detail/12"
    assert pages["euip"]["radar"] == {"level": "Market ready", "date": "2025-10-26"} and pages["euip"]["published"] == "2026-06-18"
    assert "radar" not in rec(real_ids, 1008).listings[0]  # noShow is respected
    assert rec(real_ids, 1004).listings == [] and rec(real_ids, 1004).listings_checked_at
    assert {r.project_id for r in real_ids.scalars(sc.query(cfg, view="listed"))} == {"1001", "1008"}
    assert ("On an EU platform", 2, "listed") in sc.funnel(real_ids, cfg)


def test_partner_texts_are_neither_asked_nor_stored(real_ids, cfg):
    _, portal = run(real_ids, cfg, [item(11, 1001, title=["SECRET TITLE"], createdBy=["account1"])])
    body = portal.calls[0][2]
    for word in ("title", "teaser", "resultDescription", "specificallyNeed", "contributor", "createdBy"):
        assert word not in body
    r = rec(real_ids, 1001)
    assert "SECRET" not in json.dumps([r.listings, r.card]) and "account1" not in json.dumps(r.listings)


def test_the_card_uses_a_page_as_a_lead_never_as_proof(real_ids, cfg):
    before = {r.project_id: (r.result_type, r.clinical_level, r.card["route"]["key"]) for r in real_ids.query(ScreeningRecord)}
    run(real_ids, cfg, FOUND)
    r = rec(real_ids, 1008)
    assert "page on an EU platform" in r.card["route"]["why"] and "own page" in r.card["questions"][0]
    assert before == {x.project_id: (x.result_type, x.clinical_level, x.card["route"]["key"]) for x in real_ids.query(ScreeningRecord)}


@pytest.mark.parametrize("bad", [{"status": 503}, {"total": 0}, {"total": 99999}, {"total": 9}, {"body": b"<html>"}, {"body": b"[]"},
                                 {"boom": HttpError("x")}, {"boom": TimeoutError("x")}])
def test_a_failed_or_partial_read_changes_nothing(real_ids, cfg, bad):
    run(real_ids, cfg, FOUND)
    real_ids.commit()
    before = rec(real_ids, 1001).listings
    with pytest.raises(sc.ScreeningError):
        run(real_ids, cfg, FOUND[:1], **bad)
    real_ids.rollback()
    assert rec(real_ids, 1001).listings == before


def test_withdrawn_pages_go_and_links_by_people_stay(real_ids, cfg, tmp_path):
    run(real_ids, cfg, FOUND)
    r = rec(real_ids, 1001)
    assert sl.add_link(real_ids, r, cfg, by="ana", url=RADAR) and not sl.add_link(real_ids, r, cfg, by="ana", url=RADAR)
    run(real_ids, cfg, FOUND[:1])
    assert [e["url"] for e in rec(real_ids, 1001).listings] == [RADAR] and rec(real_ids, 1008).listings == []
    fill(tmp_path)
    found, _ = sc.read_programme(CFG["programmes"][0], *[str(tmp_path / CFG["programmes"][0][k].rsplit("/", 1)[-1])
                                                          for k in ("projects_url", "deliverables_url")], CFG)
    sc.store(real_ids, {"1001": {**found["1"], "project_id": "1001"}}, CFG)
    r = rec(real_ids, 1001)
    assert r.listings[0]["by"] == "ana" and "own page" in r.card["questions"][0]  # a CORDIS reload keeps them
    sl.remove_link(real_ids, r, cfg, by="ana", url=RADAR)
    assert r.listings == [] and len(r.history) == 2


def test_only_the_page_of_a_result_is_accepted(cfg):
    assert sl.platform_of(RADAR, cfg) == "radar"
    assert sl.platform_of(cfg["platforms"]["hrp"]["page"].format(id=5), cfg) == "hrp"
    for url in ("", "http://innovation-radar.ec.europa.eu/x", "https://innovation-radar.ec.europa.eu/", "https://evil.eu/innovation/1",
                "https://innovation-radar.ec.europa.eu@evil.eu/x", "https://innovation-radar.ec.europa.eu.evil.eu/x",
                "javascript:alert(1)", "https://ec.europa.eu/other", RADAR + '"onclick="x'):
        with pytest.raises(sc.ScreeningError):
            sl.platform_of(url, cfg)


def test_csv_of_links_is_all_or_nothing(real_ids, cfg):
    text = f"\ufeffproject_id;url;contact\n1001;{RADAR};Jane Doe\n1001;{RADAR};\n999999;{RADAR};\n"
    assert sl.import_links(real_ids, text, cfg, by="ana") == {"added": 1, "already_there": 1, "not_in_screening": 1}
    assert "Jane" not in json.dumps(rec(real_ids, 1001).listings)
    with pytest.raises(sc.ScreeningError, match="line 3"):
        sl.import_links(real_ids, f"project_id,url\n1008,{RADAR}\n1008,https://x.eu/1\n", cfg, by="ana")
    assert rec(real_ids, 1008).listings == []
    with pytest.raises(sc.ScreeningError, match="columns"):
        sl.import_links(real_ids, "a,b\n", cfg, by="ana")


def test_pages_and_permissions(real_ids, cfg, monkeypatch):
    c = client(real_ids, monkeypatch)
    assert "not checked yet" in c.get("/screening").text and "Not checked yet" in c.get("/screening/1001").text
    run(real_ids, cfg, FOUND)
    real_ids.commit()
    card = c.get("/screening/1001").text
    assert "EU Innovation Platform, result 12" in card and "Innovation Radar: market ready" in card and "not copied here" in card
    assert "No page found on" in c.get("/screening/1004").text
    listed = c.get("/screening?view=listed").text
    assert "ACR1<" in listed and "ACR4<" not in listed and "Horizon Results Platform" in listed
    assert "note=" in c.post("/screening/1004/page", data={"url": RADAR}).headers["location"]
    assert "error=" in c.post("/screening/1004/page", data={"url": "https://x.eu"}).headers["location"]
    csv_ = c.get("/screening.csv?view=listed").text
    assert RADAR in csv_ and csv_.splitlines()[0].endswith("eu_platform_pages,innovation_radar")
    assert "note=" in c.post("/screening/1004/unpage", data={"url": RADAR}).headers["location"]
    v = client(real_ids, monkeypatch, "viewer")
    assert "Add a page you found" not in v.get("/screening/1001").text
    assert v.post("/screening/platforms").status_code == 403 and v.post("/screening/1001/page", data={"url": RADAR}).status_code == 403


def test_check_now_and_cli(real_ids, monkeypatch, tmp_path, capsys):
    from forge.cli import cmd_screening

    import forge.connectors.http as http
    import forge.web.screening as web

    portal = Portal([item(11, 1001)])
    monkeypatch.setattr(web, "UrllibTransport", lambda: portal)
    monkeypatch.setattr(http, "UrllibTransport", lambda: portal)
    where = client(real_ids, monkeypatch).post("/screening/platforms").headers["location"]
    assert "view=listed" in where and "1%20published" in where
    args = dict(action="platforms", csv=None, max_age_days=7)
    real_ids.expire_all()
    assert cmd_screening(NS(**args), real_ids) == 0 and "already checked" in capsys.readouterr().out and len(portal.calls) == 1
    assert cmd_screening(NS(**{**args, "max_age_days": 0}), real_ids) == 0 and len(portal.calls) == 2
    f = tmp_path / "radar.csv"
    f.write_text(f"project_id,url\n1008,{RADAR}\n")
    assert cmd_screening(NS(**{**args, "csv": str(f)}), real_ids) == 0 and "added: 1" in capsys.readouterr().out
    portal.status = 500
    assert cmd_screening(NS(**{**args, "max_age_days": 0}), real_ids) == 1


def test_demo_examples_are_left_alone(session, cfg):
    from forge.seed import _seed_screening

    _seed_screening(session)
    got, _ = run(session, cfg, FOUND)
    r = rec(session, "SYN-0001")
    assert got["matched"] == 0 and r.listings[0]["platform"] == "euip" and r.listings_checked_at is None
