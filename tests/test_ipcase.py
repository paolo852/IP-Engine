"""IP check (T39): rights, comparisons, prior-art dates, FTO by country, price, reopening."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from forge import ipcase as ip
from forge.config import ConfigError, load_governance_config
from forge.db.base import make_session_factory
from forge.db.models import Asset, AssetType, IpCase
from forge.enrichment.claim_compare import propose_chart
from forge.governance import Principal
from forge.llm.provider import LLMResponse
from forge.output.ip_report import to_markdown

CFG = ip.load_ipcase_config()
GOV = load_governance_config("config/governance.yaml")
TODAY = date(2026, 12, 22)
V2 = ("The sensor has a palladium film. A clamp band holds it on the pipe. It harvests energy from vibration. "
      "The film is 35 um thick.")
CLAIMS = ("1. A sensor comprising a palladium film with a thickness of 40 to 60 um and a magnetic mount. "
          "2. The sensor of claim 1, powered by vibration.")


@pytest.fixture()
def case(session):
    a = Asset(asset_type=AssetType.patent, source_layer="L1.test", title="Synthetic sensor")
    session.add(a)
    session.flush()
    c = ip.create_case(session, a, title="Licence V2", question="acquire", by="pm")
    ip.add_version(session, c, label="V2", description=V2, source="spec V2", by="pm")
    ip.set_activities(session, c, [{"country": "de", "activity": "sell", "start": "2027-12-01"},
                                   {"country": "IT", "activity": "make", "by": "Maker", "third_party": True}], by="pm")
    return c


def _ref(session, c, purpose="fto", **kw):
    data = dict(by="pm", purpose=purpose, kind="patent", title="Third-party sensor", number="EPB", source="register",
                text=CLAIMS)
    return ip.add_reference(session, c, **{**data, **kw})


def _row(session, c, ref, **kw):
    data = dict(by="pm", text="palladium film", result="match", ref_quote="a palladium film", product_quote="a palladium film")
    return ip.add_element(session, c, ref, **{**data, **kw})


def _scenario(**kw):
    raw = dict(first_year=3, last_year=7, cash_with=100000, cash_without=0, sales=2000000, probability_pct=50, rate_pct=10,
               integration=60000, upfront=80000)
    return ip.scenario_inputs({**raw, **kw})


# -- price ---------------------------------------------------------------------------
def test_price_matches_the_worked_example():
    r = ip.valuation(_scenario(), [0, 0.015, 0.03])
    assert [round(x["max_upfront"]) for x in r["rows"]] == [96644, 49651, 2658]
    assert [round(x["balance"]) for x in r["rows"]] == [16644, -30349, -77342]
    assert [x["yearly_cost"] for x in r["rows"]] == [0, 30000, 60000]
    assert round(r["break_even"], 4) == 0.0053


def test_price_uses_the_increment_and_checks_its_inputs():
    same = ip.valuation(_scenario(cash_with=150000, cash_without=50000), [0])
    assert same["rows"][0]["max_upfront"] == pytest.approx(ip.valuation(_scenario(), [0])["rows"][0]["max_upfront"])
    assert _scenario(cash_with="1;2;3;4;5")["cash_with"] == [1, 2, 3, 4, 5]
    assert ip.valuation(_scenario(sales=0), [0])["break_even"] is None
    # a royalty already owed to the licensor lowers the room left for third parties
    assert ip.valuation(_scenario(licensor_royalty_pct=0.5), [0])["break_even"] == pytest.approx(0.0053 - 0.005, abs=1e-4)
    for bad in (dict(probability_pct=120), dict(last_year=2), dict(cash_with="1;2"), dict(rate_pct="x"), dict(sales=-1),
                dict(first_year="")):
        with pytest.raises(ip.IpCaseError):
            _scenario(**bad)


# -- comparisons ----------------------------------------------------------------------
def test_a_row_needs_both_quotes_and_true_numbers(session, case):
    ref = _ref(session, case)
    for bad in (dict(ref_quote="a gold film"), dict(product_quote="a magnetic mount"), dict(product_quote=""),
                dict(numeric={"min": 40, "max": 60, "value": 35, "unit": "um"}, ref_quote="a thickness of 40 to 60 um",
                     product_quote="The film is 35 um thick"),
                dict(numeric={"min": 40, "max": 60, "value": 45, "unit": "um"}, ref_quote="a thickness of 40 to 60 um",
                     product_quote="The film is 35 um thick")):
        with pytest.raises(ip.IpCaseError):
            _row(session, case, ref, **bad)
    ok = _row(session, case, ref, text="40 to 60 um", result="difference", ref_quote="a thickness of 40 to 60 um",
              product_quote="The film is 35 um thick", numeric={"min": 40, "max": 60, "value": 35, "unit": "um"})
    assert ip.suspended(ok) is None


def test_dependent_claims_include_their_parents_and_missing_rows_suspend(session, case):
    ref = _ref(session, case)
    _row(session, case, ref)
    _row(session, case, ref, claim_no=2, depends_on=1, text="powered by vibration", ref_quote="powered by vibration",
         product_quote="It harvests energy from vibration")
    assert [c.code for c in ip.chart(case, ref).claims] == ["match", "match"]
    _row(session, case, ref, text="magnetic mount", result="missing", ref_quote="a magnetic mount", product_quote="",
         note="ask for drawing 4")
    ch = ip.chart(case, ref)
    assert [c.code for c in ch.claims] == ["suspended", "suspended"]     # claim 2 contains claim 1
    assert "ask for drawing 4" in ch.claims[1].text
    with pytest.raises(ip.IpCaseError):
        _row(session, case, ref, claim_no=2, depends_on=None, text="x")  # one parent per claim
    lone = _ref(session, case, number="EPC")
    _row(session, case, lone, claim_no=2, depends_on=1)
    assert ip.chart(case, lone).code == "suspended"                       # parent claim never compared


def test_alternatives_count_as_one_element(session, case):
    ref = _ref(session, case)
    diff = dict(result="difference", ref_quote="a magnetic mount", product_quote="A clamp band holds it")
    _row(session, case, ref, text="magnet", alt_group="A", **diff)
    assert ip.chart(case, ref).code == "difference"
    _row(session, case, ref, text="any holder", alt_group="A")
    ch = ip.chart(case, ref)
    assert ch.code == "match" and ch.claims[0].total == 1


# -- prior art ------------------------------------------------------------------------
def test_prior_art_dates(session, case):
    rel = date(2026, 6, 1)
    def use(**kw):
        n = len(case.references)
        return ip.prior_art_use(_ref(session, case, "prior_art", **{"number": f"X{n}", **kw}), rel)[0]
    assert use(kind="article", published_on=date(2026, 5, 31)) == "both"
    assert use(kind="article", published_on=rel) == "none"                # same day is not "before"
    assert use(kind="ep_application", published_on=date(2026, 9, 1), effective_on=date(2025, 3, 1)) == "novelty"
    assert use(kind="ep_application", published_on=date(2026, 9, 1), effective_on=rel) == "none"
    assert use(kind="ep_application", published_on=date(2026, 9, 1)) == "unknown"
    assert use(kind="other_application", published_on=date(2026, 9, 1), effective_on=date(2025, 3, 1)) == "national"
    assert use(kind="thesis") == "unknown"
    assert ip.prior_art_use(case.references[0], None)[0] == "unknown"
    with pytest.raises(ip.IpCaseError):
        use(kind="patent", published_on=date(2020, 1, 1), effective_on=date(2021, 1, 1))


def test_documents_are_never_combined_and_the_closest_must_count_for_inventive_step(session, case):
    case.relevant_date = date(2026, 6, 1)
    old = _ref(session, case, "prior_art", kind="article", number="D1", published_on=date(2020, 1, 1))
    late = _ref(session, case, "prior_art", kind="ep_application", number="D2", published_on=date(2026, 9, 1),
                effective_on=date(2025, 1, 1))
    vib = dict(text="vibration", ref_quote="powered by vibration", product_quote="It harvests energy from vibration")
    clamp = dict(text="clamp", result="difference", ref_quote="a magnetic mount", product_quote="A clamp band holds it")
    _row(session, case, old)
    _row(session, case, old, **clamp)
    for r in (late,):
        _row(session, case, r)
        _row(session, case, r, **vib)
        _row(session, case, r, **clamp)
    rows, closest = ip.prior_art(case)
    assert closest.ref is old                                            # late one matches more but is novelty-only
    assert not any(g.critical and "whole combination" in g.text for g in ip.gaps(case, CFG, today=TODAY))
    whole = _ref(session, case, "prior_art", kind="article", number="D3", published_on=date(2021, 1, 1))
    _row(session, case, whole)
    assert any(g.critical and "D3 shows the whole combination" in g.text for g in ip.gaps(case, CFG, today=TODAY))


# -- freedom to operate -----------------------------------------------------------------
def _level(case, country="DE"):
    return next(r.level for r in ip.fto_table(case, CFG, today=TODAY) if r.country == country)


def test_fto_by_country_status_and_date(session, case):
    ref = _ref(session, case)
    _row(session, case, ref)
    assert _level(case) == "open"                                        # status unknown is never "clear"
    st = dict(by="pm", country="DE", source="DPMA", today=TODAY)
    ip.set_status(session, case, ref, status="in_force", checked=TODAY, **st)
    assert (_level(case), _level(case, "IT")) == ("counsel", "open")
    ip.set_status(session, case, ref, status="in_force", checked=TODAY, expires=date(2027, 11, 30), **st)
    assert _level(case) == "lower"                                       # expires before the planned start
    ip.set_status(session, case, ref, status="ceased", checked=TODAY - timedelta(days=400), **st)
    assert _level(case) == "open"                                        # an old check does not count
    ip.set_status(session, case, ref, status="ceased", checked=TODAY, **st)
    assert _level(case) == "lower"
    with pytest.raises(ip.IpCaseError):
        ip.set_status(session, case, ref, status="ceased", checked=TODAY + timedelta(days=1), **st)


def test_a_proposed_difference_does_not_lower_the_risk_until_reviewed(session, case):
    ref = _ref(session, case)
    el = _row(session, case, ref, text="mount", result="difference", ref_quote="a magnetic mount",
              product_quote="A clamp band holds it", origin="engine")
    ip.set_status(session, case, ref, by="pm", country="DE", status="in_force", source="DPMA", checked=TODAY, today=TODAY)
    assert _level(case) == "open"
    ip.review_element(session, case, el, by="attorney", result="difference")
    assert _level(case) == "lower"


def test_searches_age_and_belong_to_a_version(session, case):
    fto = lambda: [g.text for g in ip.gaps(case, CFG, today=TODAY) if g.area == "fto"]  # noqa: E731
    assert any(t.startswith("DE: no freedom-to-operate search") for t in fto())
    s = dict(by="pm", purpose="fto", source="DB", query="q", today=TODAY)
    ip.add_search(session, case, run_on=TODAY - timedelta(days=300), countries=["DE"], **s)
    assert any("DE: last search" in t and "out of date" in t for t in fto())
    ip.add_search(session, case, run_on=TODAY, countries=["DE", "IT"], unavailable="national utility models", **s)
    assert any("national utility models" in t for t in fto()) and not any("out of date" in t for t in fto())
    assert "2025-06-22" in " ".join(ip.summarise(case, CFG, today=TODAY).limits)   # 18 months before the search
    ip.add_version(session, case, label="V3", description=V2, source="spec V3", by="pm")
    assert any("DE: the search was made for an earlier version" in t for t in fto())


# -- rights ----------------------------------------------------------------------------
def test_rights_gaps_name_the_document_to_ask_for(session, case):
    r = ip.save_right(session, case, by="pm", kind="know_how", name="Manual", holder="University", source="p. 1",
                      contributors="Partner Ltd", terms={"territories": "IT", "sublicence": "no", "public_funding": "yes"})
    text = {g.text: g for g in ip.gaps(case, CFG, today=TODAY) if g.area == "rights"}
    for part in ("nobody is shown to have the power", "also signed or developed by Partner Ltd", "not granted in DE",
                 "no sublicence, but Maker would make", "Grant Agreement not read", "Consortium Agreement not read"):
        assert any(part in t and g.critical and g.ask for t, g in text.items()), part
    ip.save_right(session, case, by="pm", right=r, kind="know_how", name="Manual", holder="University", grantor="TTO Ltd",
                  grant_document="Mandate 2024", source="p. 1", terms={"territories": "worldwide", "public_funding": "no"})
    now = [g for g in ip.gaps(case, CFG, today=TODAY) if g.area == "rights"]
    assert any("holder (University) and grantor (TTO Ltd) differ" in g.text and "Mandate 2024" in g.ask for g in now)
    assert not any("not granted in" in g.text or "Grant Agreement" in g.text for g in now)


# -- reopening ---------------------------------------------------------------------------
def test_only_the_conclusions_involved_are_reopened(session, case):
    right = ip.save_right(session, case, by="pm", kind="patent", name="A", source="reg")
    other = ip.save_right(session, case, by="pm", kind="patent", name="C", source="reg")
    mk = lambda **d: ip.add_finding(session, case, by="pm", area="fto", nature="interpretation", statement=str(d),  # noqa: E731
                                    source="s", would_change="w", depends=d)
    f = {"version": mk(version=True), "de": mk(countries=["DE"]), "it": mk(countries=["IT"]),
         "right": mk(rights=[str(right.id)]), "other": mk(rights=[str(other.id)])}
    for x in f.values():
        ip.settle_finding(session, case, x, by="attorney", note="opinion 1")
    state = lambda: {k for k, x in f.items() if x.status == "reopened"}  # noqa: E731
    ip.set_activities(session, case, [a for a in case.activities if a["country"] == "IT"], by="pm")
    assert state() == {"de"}
    ip.save_right(session, case, by="pm", right=right, kind="patent", name="A", holder="New owner", source="reg")
    assert state() == {"de", "right"}
    ip.add_version(session, case, label="V3", description="Different.", source="s", by="pm")
    assert state() == {"de", "right", "version"}
    assert "V3 replaces V2" in f["version"].reopened_why and f["version"].settled_note == "opinion 1"


def test_a_new_version_keeps_only_matches_still_in_the_text(session, case):
    ref = _ref(session, case)
    film = _row(session, case, ref)
    clamp = _row(session, case, ref, text="mount", result="difference", ref_quote="a magnetic mount",
                 product_quote="A clamp band holds it")
    for e in (film, clamp):
        ip.review_element(session, case, e, by="attorney", result=e.result)
    old = ip.current_version(case)
    # the clamp is still there, but a magnet was added: the difference must be looked at again
    r = ip.add_version(session, case, label="V3", description=V2 + " A magnet helps.", source="s", by="pm")
    assert (r["kept"], r["again"]) == (1, 1)
    new = {e.text: e for e in case.elements if e.version_id == ip.current_version(case).id}
    assert new["palladium film"].reviewed_by == "attorney" and new["mount"].reviewed_by is None
    assert ip.chart(case, ref).code == "suspended" and ip.chart(case, ref, old).code == "difference"  # history intact
    with pytest.raises(ip.IpCaseError):
        ip.review_element(session, case, film, by="attorney", result="match")


# -- committee ----------------------------------------------------------------------------
def test_committing_with_open_critical_points_needs_conditions(session, case):
    with pytest.raises(ip.IpCaseError, match="critical point"):
        ip.decide(session, case, CFG, by="board", decision="option", rationale="promising", today=TODAY)
    d = ip.decide(session, case, CFG, by="board", decision="option", rationale="promising", conditions="know-how confirmed",
                  today=TODAY)
    assert d["open_critical"] and not ip.last_decision(case)["changed_since"]
    ip.save_right(session, case, by="pm", kind="patent", name="A", source="reg")
    assert ip.last_decision(case)["changed_since"]
    with pytest.raises(ip.IpCaseError):
        ip.decide(session, case, CFG, by="board", decision="archive", rationale=" ", today=TODAY)


def test_summary_points_at_the_next_question_and_never_clears_fto(session, case):
    s = ip.summarise(case, CFG, today=TODAY)
    assert s.level == "critical" and s.next.critical and s.next.ask
    assert next(a for a in s.areas if a["key"] == "product")["facts"] == 2      # two activities, version not confirmed
    sc = ip.add_scenario(session, case, by="pm", label="S", inputs=_scenario(), assumptions="invented")
    ip.approve_scenario(session, case, sc, by="board")
    ip.add_variant(session, case, by="pm", description="glue", keeps_benefit="yes", source="bench", cost=5000, loss_pct=2)
    assert any("Easy to design around: glue" in g.text for g in ip.gaps(case, CFG, today=TODAY))
    ip.set_activities(session, case, [{"country": "FR", "activity": "sell"}], by="pm")
    assert ip.summarise(case, CFG, today=TODAY).stale_scenario
    with pytest.raises(ip.IpCaseError):
        ip.approve_scenario(session, case, sc, by="board")
    ip.add_scenario(session, case, by="pm", label="Weak", inputs=_scenario(cash_with=10000), assumptions="invented")
    assert ip.summarise(case, CFG, today=TODAY).level == "price"
    md = to_markdown(case, CFG, today=TODAY)
    assert "not a legal opinion" in md and "## History" in md
    assert "free to operate" not in md.lower()


def test_planned_disclosure_warns_before_filing(session, case):
    ip.add_disclosure(session, case, by="pm", what="Conference talk", on=TODAY + timedelta(days=30))
    ip.add_disclosure(session, case, by="pm", what="Far demo", on=TODAY + timedelta(days=300))
    hits = [g.text for g in ip.gaps(case, CFG, today=TODAY) if "no filing decision" in g.text]
    assert len(hits) == 1 and "Conference talk" in hits[0] and "in 30 days" in hits[0]


def test_config_is_checked(tmp_path):
    import yaml

    good = yaml.safe_load(open("config/ipcase.yaml"))
    assert "NO" in good["epc_countries"]
    for bad in ({"search_max_age_days": "x"}, {"epc_countries": ["IT", False]}, {"valuation": {"royalty_steps": [2]}},
                {"design_around": {}}):
        p = tmp_path / "i.yaml"
        p.write_text(yaml.safe_dump({**good, **bad}))
        with pytest.raises(ConfigError):
            ip.load_ipcase_config(str(p))


# -- Engine proposal ------------------------------------------------------------------------
class FakeLLM:
    model = "fake"

    def __init__(self, rows, counter=()):
        self.answers, self.calls = [{"rows": rows}, {"counter": list(counter)}], []

    def complete(self, system, user, *, json_schema=None, max_tokens=None):
        self.calls.append((system, user))
        return LLMResponse(text=json.dumps(self.answers[len(self.calls) - 1]), model="fake")


def _r(**kw):
    return {"claim_no": 1, "element": "film", "result": "match", "document_quote": "a palladium film",
            "product_quote": "a palladium film", "note": "", **kw}


def test_engine_rows_without_true_quotes_are_suspended_not_dropped(session, case):
    ref = _ref(session, case)
    llm = FakeLLM([_r(), _r(element="invented", product_quote="a gold film"),
                   _r(element="thickness", document_quote="a thickness of 40 to 60 um", product_quote="The film is 35 um thick",
                      range_min=40, range_max=60, product_value=35),
                   _r(element="power", claim_no=2, depends_on=1, document_quote="powered by vibration",
                      product_quote="It harvests energy from vibration")],
                  counter=[{"row": 2, "product_quote": "A clamp band holds it on the pipe", "why": "x"},
                           {"row": 1, "product_quote": "not in the text", "why": "x"}])
    r = propose_chart(session, case, ref, llm, cfg=CFG, by="pm")
    assert (r.added, len(r.suspended), r.countered) == (4, 2, 1)
    rows = {e.text: e for e in case.elements}
    assert rows["invented"].result == "missing" and rows["thickness"].result == "missing"
    assert "counter-evidence" in ip.suspended(rows["power"]) and ip.suspended(rows["film"]) is None
    assert ip.chart(case, ref).code == "suspended"
    with pytest.raises(ip.IpCaseError):                                     # counter-evidence needs an answer
        ip.review_element(session, case, rows["power"], by="attorney", result="match")
    ip.review_element(session, case, rows["power"], by="attorney", result="match", note="the clamp is unrelated")
    # running it again keeps what a specialist reviewed
    r = propose_chart(session, case, ref, FakeLLM([_r(), _r(claim_no=2, element="new")]), cfg=CFG, by="pm")
    assert r.added == 1 and any("claim 2" in s for s in r.skipped)
    assert any(e.reviewed_by == "attorney" for e in case.elements)


def test_engine_refuses_a_text_too_long_to_read_whole(session, case):
    ref = _ref(session, case, text="x" * 50)
    with pytest.raises(ip.IpCaseError, match="longer than"):
        propose_chart(session, case, ref, FakeLLM([]), cfg={**CFG, "comparison": {"max_chars": 20}}, by="pm")


# -- access and web ----------------------------------------------------------------------------
def test_confidential_cases(session, case):
    case.confidential = True
    see = lambda name, role: ip.can_see(Principal(name, role), GOV, case)  # noqa: E731
    assert see("pm", "analyst") and see("x", "ip_counsel") and see("x", "tto") and see("x", "admin")
    assert not see("x", "analyst") and not see("x", "committee") and not see("x", "viewer")


@pytest.fixture()
def web(engine, session, monkeypatch):
    from forge.seed import seed_demo
    from forge.web.app import create_app

    report = seed_demo(session, as_of=date(2026, 6, 18))
    assert not report.errors
    cid = session.query(IpCase).one().id
    return TestClient(create_app(session_factory=make_session_factory(engine))), cid, monkeypatch, session


def test_pages_and_roles(web):
    client, cid, mp, session = web
    mp.setenv("FORGE_ROLE", "admin")
    page = client.get(f"/ip-check/{cid}")
    assert page.status_code == 200
    for text in ("96,644 €", "0.53%", "Next question", "not a legal opinion", "Suspended", "EP-FAKE-B"):
        assert text in page.text
    assert "Licence offer for sensor V2" in client.get("/ip-checks").text
    assert "# IP check" in client.get(f"/ip-check/{cid}/file.md").text
    mp.setenv("FORGE_ROLE", "analyst")
    assert client.post(f"/ip-check/{cid}/decide", data={}).status_code == 403
    assert client.post(f"/ip-check/{cid}/review", data={}).status_code == 403
    assert client.post(f"/ip-check/{cid}/nothing", data={}).status_code == 404
    mp.setenv("FORGE_ROLE", "viewer")
    assert client.get("/ip-checks").status_code == 403 and client.get(f"/ip-check/{cid}").status_code == 404


def test_every_form_over_http(web):
    client, cid, mp, session = web
    mp.setenv("FORGE_ROLE", "admin")
    mp.delenv("FORGE_EPO_OPS_KEY", raising=False)
    mp.delenv("FORGE_LLM_API_KEY", raising=False)
    mp.delenv("ANTHROPIC_API_KEY", raising=False)

    def post(action, **data):
        r = client.post(f"/ip-check/{cid}/{action}", data=data, follow_redirects=False)
        assert r.status_code == 303
        return r.headers["location"]

    case = session.get(IpCase, cid)
    ref, right, el = (str(x.id) for x in (case.references[0], case.rights[0], case.elements[0]))
    good = [
        ("review", dict(id=el, result="match")), ("activity", dict(country="FR, ES", activity="sell")),
        ("activity", dict(remove="FR:sell")),
        ("right", dict(id=right, kind="patent", name="Patent A", source="p. 3", territories="Worldwide")),
        ("reference", dict(purpose="fto", kind="patent", title="T", source="S", text="a claim")),
        ("status", dict(id=ref, country="IT", status="in_force", source="UIBM", checked="2026-01-02")),
        ("element", dict(id=ref, claim_no="1", text="new", result="missing", note="ask")),
        ("search", dict(purpose="prior_art", source="DB", query="q", run_on="2026-01-02")),
        ("finding", dict(area="fto", nature="missing", statement="s", would_change="w", on_version="1", critical="1")),
        ("relevant-date", dict(relevant_date="2026-05-01")), ("disclosure", dict(what="talk", on="2030-01-01")),
        ("variant", dict(description="glue", keeps_benefit="yes", source="bench", cost="10")),
        ("scenario", dict(label="S2", first_year="1", last_year="2", cash_with="10; 20", cash_without="0", sales="5",
                          probability_pct="50", rate_pct="8", assumptions="a")),
        ("version", dict(label="V3", description="new text", source="s")),
        ("decide", dict(decision="option", rationale="r", conditions="c")),
    ]
    for action, data in good:
        assert "?note=" in post(action, **data), (action, post(action, **data))
    assert "error=" in post("version", label="V3", description="x", source="s")
    assert "error=" in post("activity", country="Germany", activity="sell")
    assert "not%20configured" in post("reference", purpose="fto", fetch="1", number="EP1000000")
    assert "error=" in post("propose", id=ref)
    session.expire_all()
    f = session.get(IpCase, cid).findings[0]
    assert "?note=" in post("settle", id=str(f.id), note="done") and "?note=" in post("reopen", id=str(f.id), note="why")
    assert client.get(f"/ip-check/{cid}").status_code == 200
    r = client.post("/ip-checks", data=dict(asset_id=str(case.asset_id), title="N", question="file"), follow_redirects=False)
    assert client.get(r.headers["location"]).status_code == 200
    assert "error=" in client.post("/ip-checks", data=dict(asset_id="x"), follow_redirects=False).headers["location"]


def test_parse_claims_prefers_english():
    from forge.connectors.epo_ops.parser import parse_claims

    xml = ('<w xmlns:f="http://x"><f:claims lang="DE"><f:claim><f:claim-text>1. Sensor</f:claim-text></f:claim></f:claims>'
           '<f:claims lang="EN"><f:claim><f:claim-text>1. A <b>sensor</b>\n with film</f:claim-text>'
           '<f:claim-text>2. The sensor of 1</f:claim-text></f:claim></f:claims></w>')
    assert parse_claims(xml) == ("EN", "1. A sensor with film\n2. The sensor of 1")
    assert parse_claims("<w/>") == ("", "")
