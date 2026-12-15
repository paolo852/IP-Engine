"""Evaluation mode "as of" a date: admission rule, leak tests, manifest (T31a)."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from forge.causes import load_causes_config
from forge.config import load_diagnosis_config, load_dormancy_config, load_trl_config
from forge.db.models import (
    Company,
    CompanyCandidate,
    EvaluationRun,
    Evidence,
    Licence,
    NeedOutcome,
    NeedValidation,
    Source,
    Track,
)
from forge.enrichment.dossier import read_document
from forge.evaluation import Cutoff, EvaluationError, LeakError, LedgerItem, evaluate, leak_check, manifest_json
from forge.priority import load_priority_config
from forge.workflow import record_screening

from .test_dossier import GOOD, FakeLLM, _asset, _doc

CFGS = dict(cfg=load_diagnosis_config("config/diagnosis.yaml"), trl_cfg=load_trl_config("config/trl.yaml"),
            dormancy_cfg=load_dormancy_config("config/dormancy.yaml"))
CCFG = load_causes_config("config/causes.yaml")
PCFG = load_priority_config("config/priority.yaml")
AS_OF = date(2024, 1, 1)
TODAY = date(2026, 12, 15)

LATER = """Synthetic valorisation log (invented data).
In March 2025 the sensor was licensed to Invented Later Licensee SpA after a successful field pilot offshore.
Above 90 °C the housing cracks."""
LATER_FACTS = [
    {"type": "history_event", "statement": "Licensed to Invented Later Licensee SpA.",
     "quote": "In March 2025 the sensor was licensed to Invented Later Licensee SpA after a successful field pilot offshore.",
     "event_type": "licensing_attempt", "company": "Invented Later Licensee SpA", "date": "2025-03-01"},
    {"type": "limit", "statement": "Above 90 °C the housing cracks.", "quote": "Above 90 °C the housing cracks."},
]


def _run(session, asset, as_of=AS_OF, **kw):
    return evaluate(session, asset, as_of=as_of, diagnosis_cfgs=CFGS, causes_cfg=CCFG, priority_cfg=PCFG,
                    by="ana", today=TODAY, **kw)


def _company(session, name):
    c = Company(name=name, normalized_name=name.lower())
    session.add(c)
    session.flush()
    return c


@pytest.fixture
def case(session):
    """One asset with inputs on both sides of 1 Jan 2024."""
    asset = _asset(session)
    asset.key_dates = {"filing_date": "2016-05-01", "grant_date": "2025-02-01"}
    asset.legal_status = "lapsed"  # today's status: must not reach a 2024 run
    asset.encumbrances = "licensed"
    early = _doc(session, asset)  # field-trial report, 20 March 2023
    read_document(session, early, FakeLLM(GOOD))
    late = _doc(session, asset, text=LATER, title="Valorisation log", filename="log.txt", doc_date=date(2025, 4, 1))
    read_document(session, late, FakeLLM(LATER_FACTS))
    undated = _doc(session, asset, text="Synthetic undated note (invented): the sensor was demonstrated.",
                   title="Undated note", filename="note.txt", doc_date=None)
    record_screening(session, asset, dormancy_status="stalled", rights_status="clear", know_how_holder="Prof. X",
                     inactivity_reason="visibility", reason_source="corrected", checked_by="giulia")  # today
    early_co, late_co = _company(session, "Invented Early Wind GmbH"), _company(session, "Invented Later Licensee SpA")
    for co, when in ((early_co, date(2023, 6, 1)), (late_co, date(2025, 3, 1))):
        session.add(NeedValidation(asset_id=asset.id, company_id=co.id, track=Track.customer,
                                   outcome=NeedOutcome.need_confirmed, validated_by="ana", company_confirmed=True,
                                   interview_date=when))
    src = Source(source_type="cordis_public_funding", licence=Licence.public, locator="x")
    session.add_all([
        Evidence(asset=asset, source=src, stream="S1_funding", snippet="EU project OLD — x (start 2021-03-01, EU "
                 "contribution €1.00M)", observed_at=datetime(2026, 12, 1, tzinfo=timezone.utc), match_strength=0.5),
        Evidence(asset=asset, source=src, stream="S1_funding", snippet="EU project NEW — y (start 2025-06-01, EU "
                 "contribution €2.00M)", observed_at=datetime(2026, 12, 1, tzinfo=timezone.utc), match_strength=0.5),
        Evidence(asset=asset, source=src, stream="S3_roadmaps", snippet="roadmap: wind inspection",
                 observed_at=datetime(2026, 12, 1, tzinfo=timezone.utc), match_strength=0.5),
    ])
    for name, d in (("Invented Old Partner SRL", "2020-01-01"), ("Invented New Partner SRL", "2025-01-01")):
        session.add(CompanyCandidate(asset_id=asset.id, application="Blade inspection", name=name,
                                     normalized_name=name.lower(), role="development_partner", origin="cordis",
                                     reason="r", evidence=[{"ref": "cordis:project:1", "link": "l", "date": d}],
                                     score=0.5, status="candidate"))
    session.commit()
    return asset, early, late, undated


def _ledger(run):
    return {(i["ref"].split(":")[0], i["label"]): i for i in run.ledger}


def test_only_inputs_dated_on_or_before_the_cut_off_are_admitted(session, case):
    asset, early, late, undated = case
    run = _run(session, asset)
    session.commit()
    led = run.ledger
    by_ref = {i["ref"]: i for i in led}
    assert by_ref[f"document:{early.id}"]["included"]
    assert not by_ref[f"document:{late.id}"]["included"] and "after the cut-off" in by_ref[f"document:{late.id}"]["reason"]
    assert not by_ref[f"document:{undated.id}"]["included"] and "undated" in by_ref[f"document:{undated.id}"]["reason"]
    # today's screening, today's legal status and the 2025 grant date are left out
    assert all(not i["included"] for i in led if i["kind"] in ("screening", "asset_status"))
    assert not by_ref["asset.key_dates.grant_date"]["included"] and by_ref["asset.key_dates.filing_date"]["included"]
    # stream evidence: the 2021 project is dated by its content; the 2025 one and the undated roadmap are not
    ev = [i for i in led if i["kind"] == "stream_evidence"]
    assert sorted(i["included"] for i in ev) == [False, False, True]
    # companies: only the early interview and the candidate whose project predates the cut-off
    comp = {i["label"]: i["included"] for i in led if i["kind"] in ("interview", "public_company")}
    assert comp["Invented Early Wind GmbH: need_confirmed"] and not comp["Invented Later Licensee SpA: need_confirmed"]
    assert comp["Invented Old Partner SRL"] and not comp["Invented New Partner SRL"]
    assert run.leak_check == "passed"


def test_the_result_knows_nothing_after_the_cut_off(session, case):
    asset, *_ = case
    run = _run(session, asset)
    blob = manifest_json(run).split('"ledger"')[0]  # the result and manifest, not the ledger of exclusions
    assert "Later Licensee" not in blob and "90 °C" not in blob and "lapsed" not in blob
    causes = {c["cause"]: c for c in run.result["causes"]}
    assert causes["visibility"]["status"] != "not_indicated" or "Later" not in blob  # the 2025 licence is unseen
    f = {x["name"]: x for x in run.result["factors"]}
    assert f["rights_clarity"]["value"] is None or "TTO" not in f["rights_clarity"]["basis"]  # no screening yet
    assert "~12.3 years" in f["residual_life"]["basis"]  # 20 y from May 2016, at the cut-off (not ~9.4 today)
    assert "1 confirmed need" in f["companies"]["basis"]


def test_a_later_cut_off_sees_more(session, case):
    asset, *_ = case
    early_run, late_run = _run(session, asset), _run(session, asset, as_of=date(2026, 1, 1))
    admitted = lambda r: sum(1 for i in r.ledger if i["included"])  # noqa: E731
    assert admitted(late_run) > admitted(early_run)
    f = {x["name"]: x for x in late_run.result["factors"]}
    assert "2 confirmed need" in f["companies"]["basis"]


def test_manifest_freezes_configs_prompts_models_and_counts(session, case):
    asset, *_ = case
    run = _run(session, asset)
    m = run.manifest
    assert m["as_of"] == "2024-01-01" and m["run_on"] == TODAY.isoformat()
    assert "priority.yaml" in m["config_sha256"] and len(m["config_sha256"]["priority.yaml"]) == 16
    assert set(m["prompt_versions"]) >= {"profiling", "dossier", "opportunities"}
    assert any("fake-model" in x for x in m["models_behind_admitted_inputs"])
    assert "may already know" in m["contamination_risk"]
    assert m["sources"]["document"] == {"admitted": 1, "left_out": 2}
    assert session.get(EvaluationRun, run.id) is not None


def test_leak_check_catches_admitted_later_items_and_later_dates_in_text():
    led = [LedgerItem("document", "document:1", "x", "2025-01-01", True, "oops")]
    with pytest.raises(LeakError, match="admitted after"):
        leak_check({"reason": "fine"}, led, AS_OF)
    with pytest.raises(LeakError, match="2025-03-01"):
        leak_check({"factors": [{"basis": "event on 2025-03-01"}]}, [], AS_OF)
    with pytest.raises(LeakError, match="year 2025"):
        leak_check({"reason": "licensed in 2025"}, [], AS_OF)
    leak_check({"reason": "filed 2016-05-01, tested in 2023"}, [], AS_OF)  # earlier dates are fine


def test_a_leaking_run_is_never_stored(session, case, monkeypatch):
    asset, *_ = case
    import forge.evaluation as ev

    monkeypatch.setattr(ev.Cutoff, "admit", lambda self, kind, ref, label, when, **kw: (
        self.ledger.append(LedgerItem(kind, ref, label, str(when)[:10] if when else None, True, "forced")) or True))
    with pytest.raises(LeakError):
        _run(session, asset)
    session.rollback()
    assert session.query(EvaluationRun).count() == 0


def test_cut_off_must_be_in_the_past(session, case):
    asset, *_ = case
    with pytest.raises(EvaluationError):
        _run(session, asset, as_of=TODAY)


def test_cutoff_admission_rule_edges():
    cut = Cutoff(AS_OF)
    assert cut.admit("k", "r", "l", "2024-01-01")  # on the day: admitted
    assert not cut.admit("k", "r", "l", "2024-01-02")
    assert not cut.admit("k", "r", "l", None) and not cut.admit("k", "r", "l", "not a date")
    assert cut.admit("k", "r", "l", datetime(2023, 12, 31, 23, 0, tzinfo=timezone.utc))


# -- T31b: streams re-queried as of the date, contamination probe ----------------------
import json  # noqa: E402

from forge.db.models import AssetProfile  # noqa: E402
from forge.llm.provider import LLMResponse  # noqa: E402
from forge.pipeline import PipelineConfig  # noqa: E402
from forge.streams.s1_public import PublicFundingIndex, PublicProject  # noqa: E402
from forge.streams.s2_patents import CitingDoc, SearchHit, SearchResult, YearCount  # noqa: E402


def _project(pid, start, text):
    return PublicProject(id=pid, acronym=pid.upper(), title=text, start=start, ec_eur=2e6, scheme="HORIZON-RIA",
                         programme="HORIZON", text=text)


INDEX = PublicFundingIndex([
    _project("old", "2023-02-01", "hydrogen electrolyser leak detection sensor"),
    _project("new", "2025-02-01", "hydrogen electrolyser leak detection sensor network"),
    _project("nodate", None, "hydrogen electrolyser leak detection"),
])


class FakeS2:
    def __init__(self):
        self.cql = []

    def search(self, cql):
        self.cql.append(cql)
        return SearchResult(total=12, hits=[SearchHit("EP1")])

    def filings_by_year(self, cql, years):
        self.cql.append(cql)
        return [YearCount(y, 3) for y in years]

    def forward_citations(self, pid):
        return [CitingDoc("EP9", "Invented Corp GmbH", date(2022, 1, 1)),
                CitingDoc("EP10", "Invented Corp GmbH", date(2025, 1, 1)), CitingDoc("EP11", "X", None)]


def _profiled(session, asset):
    src = Source(source_type="llm_enrichment", licence=Licence.internal, locator="t")
    session.add(AssetProfile(asset_id=asset.id, source=src, problem="hydrogen leaks are detected late",
                             solution="printed sensor", applications=["hydrogen electrolyser leak detection"],
                             query_terms=["hydrogen electrolyser", "leak detection"], model="profile-model",
                             prompt_version="t", candidate_applications=[]))
    session.commit()


def _replay(s2=None):
    return {"pipeline_cfg": PipelineConfig.from_files(), "public_index": INDEX, "s2_client": s2}


def test_streams_are_re_queried_with_each_source_filtered_to_the_date(session, case):
    asset, *_ = case
    _profiled(session, asset)
    s2 = FakeS2()
    run = _run(session, asset, replay=_replay(s2))
    led = run.ledger
    eu = [i for i in led if i["kind"] == "eu_project"]
    assert any(i["included"] and i["date"] == "2023-02-01" for i in eu)
    assert any(not i["included"] and "1 matching project(s) started after" in i["label"] for i in eu)
    assert all("NEW" not in i["label"] for i in eu if i["included"])
    # EPO OPS queried with the date in the query; the 2025 and undated citations left out
    assert all("pd<=20240101" in c for c in s2.cql)
    pat = next(i for i in led if i["kind"] == "patents")
    assert pat["included"] and "pd<=2024-01-01" in pat["reason"]
    # stored records are replaced, the profile that formed the queries is a contamination risk
    assert any(i["ref"] == "evidence:stored" and not i["included"] for i in led)
    assert "profile-model" in run.manifest["contamination_risk"]
    assert run.manifest["streams"].startswith("re-queried")
    f = {x["name"]: x for x in run.result["factors"]}
    assert f["market_signals"]["value"] is not None  # market pull is known again in a past run
    assert run.leak_check == "passed"


def test_roadmaps_need_a_publication_date_on_or_before_the_cut_off(session, case):
    asset, *_ = case
    _profiled(session, asset)
    early = _run(session, asset, as_of=date(2021, 1, 1), replay=_replay())
    late = _run(session, asset, as_of=date(2026, 1, 1), replay=_replay())
    rm = lambda r: {i["label"]: i["included"] for i in r.ledger if i["kind"] == "roadmap"}  # noqa: E731
    hyd = "roadmap: EU Hydrogen Strategy for a Climate-Neutral Europe"
    assert rm(early).get(hyd) is True and rm(late).get(hyd) is True  # published 8 July 2020
    for r in (early, late):  # the generic demo entries carry no date: never used
        assert all(not ok for label, ok in rm(r).items() if "Photonics" in label or "Optical" in label)


def test_without_a_profile_the_stored_records_are_used_by_date(session, case):
    asset, *_ = case
    run = _run(session, asset, replay=_replay())
    assert any(i["kind"] == "query_terms" and not i["included"] for i in run.ledger)
    assert any(i["kind"] == "stream_evidence" for i in run.ledger)
    assert run.manifest["streams"].startswith("stored")


class ProbeLLM:
    model = "probe-model"

    def __init__(self, payload):
        self.payload, self.user = payload, None

    def complete(self, system, user, *, json_schema=None, max_tokens=None):
        self.user = user
        if isinstance(self.payload, Exception):
            raise self.payload
        return LLMResponse(model="probe-model", usage={}, text=json.dumps(self.payload))


def test_contamination_probe_is_recorded_and_never_feeds_the_result(session, case):
    asset, *_ = case
    llm = ProbeLLM({"known": True, "events": [{"year": 2022, "event": "pilot"},
                                              {"year": 2025, "event": "licensed to a company"}]})
    run = _run(session, asset, probe_llm=llm)
    p = run.manifest["contamination_probe"]
    assert p["after_cut_off"] == 1 and "may already know" in p["verdict"] and p["model"] == "probe-model"
    assert "<asset>" in llm.user and asset.title in llm.user
    assert "licensed to a company" not in json.dumps(run.result)
    unknown = _run(session, asset, probe_llm=ProbeLLM({"known": False, "events": []}))
    assert "does not recognise" in unknown.manifest["contamination_probe"]["verdict"]
    failed = _run(session, asset, probe_llm=ProbeLLM(RuntimeError("no key")))
    assert failed.manifest["contamination_probe"]["status"] == "failed"


def test_dated_s2_client_filters_citations_and_years():
    from forge.replay import DatedPublicIndex, DatedS2Client

    c = DatedS2Client(FakeS2(), AS_OF)
    kept = c.forward_citations("EP1")
    assert [x.publication_id for x in kept] == ["EP9"] and c.citations_left_out == 2
    assert [y.year for y in c.filings_by_year("x", [2022, 2023, 2024, 2025])] == [2022, 2023, 2024]
    d = DatedPublicIndex(INDEX, AS_OF)
    assert {p.id for p, _ in d.query("hydrogen electrolyser leak")} == {"old"}
    assert d.left_out_later == 1 and d.left_out_undated == 1


def test_report_from_a_run_uses_only_what_the_run_admitted(session, case):
    from forge.output.report import SECTIONS, blank_template, report_from_run, to_markdown

    asset, *_ = case
    run = _run(session, asset, probe_llm=ProbeLLM({"known": False, "events": []}))
    md = to_markdown(report_from_run(asset, run))
    for letter, title, _, _ in SECTIONS:
        assert f"## {letter}. {title}" in md
    assert "evaluation as of 2024-01-01" in md and "Field trial report" in md
    assert "Later Licensee" not in md and "Valorisation log" not in md
    assert "Invented Early Wind GmbH" in md  # the 2023 interview, admitted
    assert "Contamination probe (probe-model)" in md
    blank = blank_template()
    assert all(f"## {x}." in blank for x in "ABCDE") and "assumed — to verify" in blank
    assert "_Source:_" in blank


class FakeTedForReplay:
    """Returns a notice before and one after the cut-off, whatever the query says."""

    def __init__(self):
        self.queries = []

    def search(self, query, *, limit):
        from forge.streams.s5_procurement import parse_search

        self.queries.append(query)
        raw = [{"publication-number": n, "notice-type": "cn-standard", "publication-date": d,
                "buyer-name": {"ENG": ["Invented Grid Operator SpA"]}, "buyer-country": ["ITA"],
                "notice-title": {"ENG": "Hydrogen leak detection sensors"}}
               for n, d in (("11-2023", "2023-06-01+01:00"), ("22-2025", "2025-02-01+01:00"))]
        return parse_search(json.dumps({"notices": raw, "totalNoticeCount": 2}))


def test_ted_is_replayed_up_to_the_cut_off_and_later_notices_never_enter(session, case):
    asset, *_ = case
    _profiled(session, asset)
    ted = FakeTedForReplay()
    run = _run(session, asset, replay={**_replay(), "ted_client": ted})
    assert all("publication-date<=20240101" in q for q in ted.queries)
    tenders = [i for i in run.ledger if i["kind"] == "public_tender"]
    assert [i["date"] for i in tenders if i["included"]] == ["2023-06-01"]
    assert not any("22-2025" in i["ref"] for i in tenders)  # filtered locally too, not only by the query
    assert run.leak_check == "passed"
    old = _run(session, asset, as_of=date(2015, 1, 1), replay={**_replay(), "ted_client": ted})
    t = next(i for i in old.ledger if i["kind"] == "public_tender")
    assert not t["included"] and "not measurable" in t["reason"]
    off = _run(session, asset, replay=_replay())
    assert any(i["kind"] == "public_tender" and "switched off" in i["reason"] for i in off.ledger)
