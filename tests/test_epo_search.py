"""EPO search from an IP check (T40): queries, families, ranking, triage, limits."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from forge import epo_search as epo
from forge import ipcase as ip
from forge.connectors.epo_ops.client import OpsClient, OpsError
from forge.connectors.epo_ops.parser import parse_biblio, parse_family
from forge.db.base import make_session_factory
from forge.db.models import Asset, AssetType, IpCandidate, IpCase
from forge.llm.provider import LLMResponse
from forge.output.ip_report import to_markdown

CFG = ip.load_ipcase_config()
TODAY = date(2026, 12, 22)
CONCEPTS = "leak sensor; gas sensor\nenergy harvesting\nvibration"


def doc(num, kind="A1", cc="EP", family=None, pub="20200101", prio="20190101", title="T", cited=()):
    refs = "".join(f'<citation><patcit><document-id document-id-type="docdb"><country>{c[:2]}</country><doc-number>{c[2:-2]}'
                   f'</doc-number><kind>{c[-2:]}</kind></document-id></patcit></citation>' for c in cited)
    prios = "".join(f'<priority-claim sequence="{i}"><document-id document-id-type="docdb"><country>IT</country><doc-number>{i}'
                    f'</doc-number><date>{d}</date></document-id></priority-claim>' for i, d in enumerate(prio.split(), 1))
    return (f'<exchange-document family-id="{family or num}" country="{cc}" doc-number="{num}" kind="{kind}"><bibliographic-data>'
            f'<publication-reference><document-id document-id-type="docdb"><country>{cc}</country><doc-number>{num}</doc-number>'
            f'<kind>{kind}</kind><date>{pub}</date></document-id></publication-reference>'
            f'<priority-claims>{prios}</priority-claims><invention-title lang="en">{title}</invention-title>'
            f'<references-cited>{refs}</references-cited></bibliographic-data>'
            f'<abstract lang="en"><p>Abstract of {num}</p></abstract></exchange-document>')


def page(*docs, total=None):
    return (f'<w xmlns="http://www.epo.org/exchange" xmlns:ops="http://ops.epo.org"><ops:biblio-search total-result-count="'
            f'{len(docs) if total is None else total}"/>{"".join(docs)}</w>').encode()


FAMILY = (b'<w xmlns:ops="http://ops.epo.org" xmlns="http://www.epo.org/exchange"><ops:family-member><publication-reference>'
          b'<document-id document-id-type="docdb"><country>EP</country><doc-number>1</doc-number><kind>B1</kind><date>20220101</date>'
          b'</document-id></publication-reference></ops:family-member></w>')
CLAIMS = b'<w><claims lang="EN"><claim><claim-text>1. A leak sensor powered by vibration.</claim-text></claim></claims></w>'


class FakeOps:
    """answers: list of (substring of the query, response bytes | exception)."""

    def __init__(self, *answers, biblio=None):
        self.answers, self.biblio, self.sent = answers, biblio or {}, []

    def search_biblio(self, cql, start, end):
        self.sent.append((cql, start, end))
        for key, body in self.answers:
            if key in cql:
                if isinstance(body, Exception):
                    raise body
                return body(start) if callable(body) else body
        return None

    def fetch_biblio(self, ref):
        if ref not in self.biblio:
            raise OpsError("not found")
        return SimpleNamespace(payload=self.biblio[ref], retrieved_at=TODAY)

    def fetch_claims(self, ref):
        return CLAIMS, "url"

    def fetch_family(self, ref):
        return FAMILY


@pytest.fixture()
def case(session):
    a = Asset(asset_type=AssetType.patent, source_layer="L1.test", title="Synthetic sensor", classification_codes=["G01N  27/12"])
    session.add(a)
    session.flush()
    c = ip.create_case(session, a, title="Licence V2", question="acquire", by="pm", relevant_date=date(2021, 1, 1))
    ip.add_version(session, c, label="V2", description="A leak sensor harvests energy from vibration.", source="spec", by="pm")
    ip.set_activities(session, c, [{"country": "DE", "activity": "sell"}], by="pm")
    return c


def _run(session, case, client, purpose="fto", concepts=CONCEPTS, classes="", cfg=CFG):
    plan = epo.build_plan(case, cfg, purpose=purpose, concepts=concepts, classes=classes)
    return epo.run_search(session, case, plan, client, cfg=cfg, by="pm", today=TODAY)


# -- the plan ------------------------------------------------------------------------
def test_queries_cover_every_concept_then_all_but_one(case):
    plan = epo.build_plan(case, CFG, purpose="fto", concepts=CONCEPTS)
    assert plan.queries[0].cql == '(ta="leak sensor" or ta="gas sensor") and (ta="energy harvesting") and (ta="vibration")'
    assert [q.matched for q in plan.queries] == [3, 2, 2, 2]
    two = epo.build_plan(case, CFG, purpose="fto", concepts="a\nb")
    assert len(two.queries) == 1                                     # one concept alone, no class: too broad
    assert len(epo.build_plan(case, CFG, purpose="fto", concepts="a\nb", classes="g01n 27/12").queries) == 3


def test_prior_art_queries_stop_after_the_relevant_date(case):
    assert epo.build_plan(case, CFG, purpose="prior_art", concepts=CONCEPTS).queries[0].cql.endswith("and pd<=20230101")
    case.relevant_date = None
    with pytest.raises(ip.IpCaseError, match="relevant date"):
        epo.build_plan(case, CFG, purpose="prior_art", concepts=CONCEPTS)


def test_plan_refuses_what_epo_or_confidentiality_cannot_take(case):
    for bad, msg in (("", "at least one"), ("one", "one concept alone"), ("a sensor that harvests energy from pipes\nb", "sentence"),
                     ("\n".join("abcdefghijk"), "11 terms")):
        with pytest.raises(ip.IpCaseError, match=msg):
            epo.build_plan(case, CFG, purpose="fto", concepts=bad)
    with pytest.raises(ip.IpCaseError, match="class"):
        epo.build_plan(case, CFG, purpose="fto", concepts=CONCEPTS, classes="sensors")
    # query syntax typed in a term cannot change the query
    q = epo.build_plan(case, CFG, purpose="fto", concepts='x" or pa="acme\nb').queries[0].cql
    assert q.count('"') == 4


# -- running -------------------------------------------------------------------------
def test_families_are_grouped_ranked_and_explained(session, case):
    both = page(doc("1", family="F1", title="All"), doc("2", "B1", family="F1", title="All granted"))
    r = _run(session, case, FakeOps(('leak sensor" or ta="gas sensor") and (ta="energy harvesting") and', both),
                                    ('ta="vibration"', page(doc("3", title="Partial"), doc("1", family="F1")))))
    assert [(c.number, c.why) for c in case.candidates] == [("EP2B1", "every concept"), ("EP3A1", "2 of 3 concepts")]
    assert {m["number"] for m in case.candidates[0].members} == {"EP1A1", "EP2B1"}
    assert r.auto and r.results == 2 and r.countries == ["DE"] and len(r.detail["queries"]) == 4


def test_prior_art_is_sorted_by_date_rules(session, case):
    body = page(doc("1", pub="20200101"), doc("2", pub="20210601", prio="20200601"), doc("3", pub="20210601", prio="20210201"),
                doc("4", cc="US", pub="20210601", prio="20200601"))
    r = _run(session, case, FakeOps(("ta=", body)), purpose="prior_art")
    why = {c.number: c.why for c in case.candidates}
    assert set(why) == {"EP1A1", "EP2A1", "US4A1"} and "1 families" in r.exclusions
    assert "novelty and inventive step" in why["EP1A1"] and "novelty only" in why["EP2A1"] and "national law" in why["US4A1"]


def test_documents_cited_in_our_examination_come_first(session, case):
    ip.add_reference(session, case, by="pm", purpose="own", kind="patent", number="EP999001B1", title="Ours", source="register")
    client = FakeOps(("pn=EP77", page(doc("77", title="Cited"))), ("ta=", page(doc("1"))),
                     biblio={"EP999001B1": page(doc("999001", "B1", cited=["EP77A1", "US88A1"]))})
    r = _run(session, case, client, purpose="prior_art")
    assert case.candidates[0].number == "EP77A1" and "cited in the examination of EP999001B1" in case.candidates[0].why
    assert any("1 of 2 documents read" in x for x in r.detail["limits"])       # US88 did not come back: said


def test_pages_failures_and_unread_results_are_recorded(session, case):
    client = FakeOps(('energy harvesting") and (ta="vibration")', lambda start: page(doc(str(start)), total=450)),
                     ("ta=", OpsError("quota exceeded")))
    r = _run(session, case, client)
    q = r.detail["queries"]
    assert (q[0]["read"], q[0]["total"]) == (200, 450) and q[2]["error"] == "quota exceeded"
    assert any("200 of 450" in x for x in r.detail["limits"]) and any("quota" in x for x in r.detail["limits"])
    n = len(case.searches)
    with pytest.raises(ip.IpCaseError, match="did not answer"):
        _run(session, case, FakeOps(("ta=", OpsError("down"))))
    assert len(case.searches) == n                                             # a failed search is not a search


def test_known_documents_are_the_check_and_are_not_proposed_again(session, case):
    ip.add_reference(session, case, by="pm", purpose="fto", kind="patent", number="EP1A1", title="Known", source="register")
    ip.add_reference(session, case, by="pm", purpose="fto", kind="patent", number="EP50B1", title="Missed", source="register")
    r = _run(session, case, FakeOps(("ta=", page(doc("1"), doc("2")))))
    assert [c.number for c in case.candidates] == ["EP2A1"] and r.detail["known_found"] == ["EP1A1"]
    texts = [g.text for g in ip.gaps(case, CFG, today=TODAY)]
    assert any("did not bring up EP50B1," in t for t in texts)


# -- triage --------------------------------------------------------------------------
def test_exclusion_is_remembered_within_a_version_only(session, case):
    client = FakeOps(("ta=", page(doc("1"), doc("2"))))
    _run(session, case, client)
    with pytest.raises(ip.IpCaseError, match="reason"):
        epo.exclude_candidates(session, case, [str(case.candidates[0].id)], by="pm", reason=" ")
    epo.exclude_candidates(session, case, [str(case.candidates[0].id)], by="pm", reason="optical")
    _run(session, case, client)
    session.refresh(case)
    assert sorted((c.number, c.status) for c in case.candidates) == [("EP1A1", "excluded"), ("EP1A1", "excluded"), ("EP2A1", "proposed")]
    ip.add_version(session, case, label="V3", description="A leak sensor with a battery.", source="spec", by="pm")
    r = _run(session, case, client)
    again = next(c for c in case.candidates if c.search_id == r.id and c.number == "EP1A1")
    assert again.status == "proposed" and "excluded for an earlier version: optical" in again.why


def test_adding_reads_claims_and_family_and_points_to_the_register(session, case):
    _run(session, case, FakeOps(("ta=", page(doc("1", "B1")))))
    c = case.candidates[0]
    ref = epo.add_candidate(session, case, c, FakeOps(biblio={"EP1B1": page(doc("1", "B1", prio="20190301 20190101"))}), by="pm")
    assert ref.text.startswith("1. A leak sensor") and ref.members[0]["number"] == "EP1B1" and c.status == "added"
    assert ref.effective_on == date(2019, 1, 1)                                # the earliest priority
    row = ip.fto_table(case, CFG, today=TODAY)[0]
    assert row.level == "open" and row.status == "unknown" and "check validation or unitary effect in DE" in row.text
    with pytest.raises(ip.IpCaseError, match="already"):
        epo.add_candidate(session, case, c, FakeOps(), by="pm")


def test_the_engine_search_never_closes_the_freedom_to_operate_check(session, case):
    r = _run(session, case, FakeOps(("ta=", page())))
    assert r.results == 0
    g = [x for x in ip.gaps(case, CFG, today=TODAY) if x.area == "fto"]
    assert any(x.critical and "only in titles and abstracts" in x.text for x in g)
    assert any("not reviewed" in x.text for x in g)
    epo.review_search(session, case, r, by="counsel")
    ip.add_search(session, case, by="pm", purpose="fto", source="National register", query="claims", run_on=TODAY, countries=["DE"],
                  today=TODAY)
    assert not [x for x in ip.gaps(case, CFG, today=TODAY) if x.area == "fto"]


def test_unseen_documents_stay_an_open_point_and_block_the_review(session, case):
    r = _run(session, case, FakeOps(("ta=", page(doc("1")))))
    assert any(g.critical and "1 document found" in g.text for g in ip.gaps(case, CFG, today=TODAY))
    with pytest.raises(ip.IpCaseError, match="every document"):
        epo.review_search(session, case, r, by="counsel")
    md = to_markdown(case, CFG, today=TODAY)
    assert "Queries sent to the EPO" in md and "not looked at yet" in md


def test_suggested_concepts_are_trimmed_to_the_limits(case):
    llm = SimpleNamespace(complete=lambda *a, **k: LLMResponse(
        text='{"concepts": [["leak sensor", "a very long phrase that is a sentence"], ["vibration"]], "classes": ["G01N 27/12", "x"]}',
        model="fake"))
    assert epo.suggest(case, llm, CFG) == ("leak sensor\nvibration", "G01N27/12")


# -- parsing and client --------------------------------------------------------------
def test_parsing_priorities_citations_and_family():
    p = parse_biblio(page(doc("5", prio="20190301 20180101", cited=["EP77A1"])))[0]
    assert (p.priority_date, p.cited, p.family_id) == ("2018-01-01", ["EP77A1"], "5")
    assert parse_family(FAMILY) == [{"number": "EP1B1", "country": "EP", "kind": "B1", "published": "2022-01-01"}]


# -- pages ---------------------------------------------------------------------------
def test_search_pages(engine, session, case, monkeypatch):
    from forge.web import ipcheck
    from forge.web.app import create_app

    session.commit()
    cid = case.id
    monkeypatch.setenv("FORGE_ROLE", "analyst")
    client = FakeOps(("ta=", page(doc("1", "B1", title="Found sensor"), doc("2"))), biblio={"EP1B1": page(doc("1", "B1"))})
    monkeypatch.setattr(ipcheck, "epo_client", lambda _: client)
    web = TestClient(create_app(session_factory=make_session_factory(engine)))
    url = f"/ip-check/{cid}/epo-search"
    assert "G01N27/12" in web.get(url).text
    form = {"purpose": "fto", "concepts": CONCEPTS, "classes": ""}
    shown = web.post(url, data={**form, "do": "preview"}).text
    assert "What will be sent" in shown and not client.sent                    # nothing leaves before the confirmation
    assert "reveal nothing confidential" in web.post(url, data={**form, "do": "run"}).text and not client.sent
    body = web.post(url, data={**form, "do": "run", "checked": "1"}).text
    assert "2 document(s) to look at" in body and "Found sensor" in body
    ids = {c.number: str(c.id) for c in session.query(IpCandidate).filter_by(case_id=cid)}
    assert "EP1B1 added" in web.post(f"/ip-check/{cid}/add-found", data={"id": ids["EP1B1"]}).text
    assert "1 document(s) excluded" in web.post(f"/ip-check/{cid}/exclude-found", data={"ids": [ids["EP2A1"]], "reason": "optical"}).text
    assert "proposed again" in web.post(f"/ip-check/{cid}/restore", data={"id": ids["EP2A1"]}).text
    monkeypatch.setenv("FORGE_ROLE", "committee")
    assert web.get(url).status_code == 403 and web.post(url, data=form).status_code == 403


def test_without_a_key_the_page_says_so(engine, session, case, monkeypatch):
    from forge.web.app import create_app

    monkeypatch.delenv("FORGE_EPO_OPS_KEY", raising=False)
    monkeypatch.setenv("FORGE_ROLE", "analyst")
    session.commit()
    web = TestClient(create_app(session_factory=make_session_factory(engine)))
    r = web.post(f"/ip-check/{case.id}/epo-search", data={"do": "run", "checked": "1", "purpose": "fto", "concepts": CONCEPTS})
    assert "EPO access is not configured" in r.text


def test_demo_search_is_added_once(session):
    from forge.seed import _seed_ip_search, seed_demo

    seed_demo(session)
    case = session.query(IpCase).one()
    assert [c.status for c in case.candidates] == ["proposed"] * 3
    _seed_ip_search(session, case.asset)
    assert sum(s.auto for s in case.searches) == 1
