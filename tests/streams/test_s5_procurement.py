"""T35: S5 public procurement from TED — query, research buyers, coverage, scoring, pipeline."""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest

from forge.config import load_corroboration_config, load_scoring_config
from forge.connectors.http import HttpResponse
from forge.db.models import Licence
from forge.streams.base import StreamResult
from forge.streams.corroboration import corroborate
from forge.streams.s5_procurement import (
    STREAM, LiveTedClient, NotMeasurable, ProcurementSearch, S5ProcurementStream, build_query, parse_notice,
    parse_search, window,
)

PROFILE = SimpleNamespace(query_terms=["hydrogen electrolyser", "leak detection", 'bad "quote"'])


def _raw(number, day, buyer, ntype="cn-standard", country="ITA", title="Supply of hydrogen leak detectors"):
    return {"publication-number": number, "notice-type": ntype, "publication-date": f"{day}+01:00",
            "buyer-name": {"ita": [buyer]}, "buyer-country": [country],
            "notice-title": {"ENG": title, "ITA": "Fornitura"}, "classification-cpv": ["38000000"]}


NOTICES = [
    _raw("100-2023", "2023-03-01", "Snam Rete Gas S.p.A."),
    _raw("101-2023", "2023-05-01", "Comune di Milano", ntype="can-standard"),
    _raw("102-2024", "2024-02-01", "Port of Rotterdam Authority", country="NLD", ntype="pin-only"),
    _raw("103-2024", "2024-03-01", "Uniwersytet Jagielloński", country="POL"),
    _raw("104-2024", "2024-04-01", "Politecnico di Milano"),
    _raw("105-2026", "2026-02-01", "Later Buyer SpA"),  # after any 2025 window
    _raw("106-2024", "2024-05-01", "Comune di Milano", ntype="corr"),  # a corrigendum is not a purchase
]


class FakeTed:
    def __init__(self, raws=NOTICES, total=None):
        self.raws, self.total, self.queries = raws, total, []

    def search(self, query, *, limit):
        self.queries.append((query, limit))
        parsed = parse_search(json.dumps({"notices": self.raws, "totalNoticeCount": self.total or len(self.raws)}))
        return ProcurementSearch(parsed.total, parsed.notices[:limit])


def _stream(client=None, **cfg):
    return S5ProcurementStream(client or FakeTed(), config={"window_years": 3, **cfg})


def test_query_has_one_ft_clause_per_term_and_the_date_window():
    q = build_query(["a", "hydrogen electrolyser", "leak detection", "hydrogen electrolyser", 'x "y"'],
                    date(2023, 1, 1), date(2025, 6, 30), fields=("FT",))
    assert q == ('(FT~("hydrogen electrolyser") OR FT~("leak detection") OR FT~("x y")) '
                 "AND publication-date>=20230101 AND publication-date<=20250630")
    default = build_query(["leak detection"], date(2023, 1, 1), date(2025, 6, 30))
    assert default.startswith('(title-proc~("leak detection") OR description-proc~("leak detection"))')
    assert build_query(["ab"], date(2023, 1, 1), date(2024, 1, 1)) == ""
    assert build_query([f"term{i}" for i in range(10)], date(2023, 1, 1), date(2024, 1, 1), max_terms=2).count("title-proc~") == 2


def test_research_buyers_are_left_out_and_later_notices_never_count():
    res = _stream().run(PROFILE, as_of=date(2025, 6, 30))
    sig = res.signal("public_procurement_notices")
    assert res.stream == STREAM and sig.value == 3  # Snam, Comune, Port — not the two universities, not 2026
    assert "2 notice(s) by universities/research bodies left out" in sig.detail
    assert "1 tender" in sig.detail and "1 award" in sig.detail and "1 planned purchase" in sig.detail
    ev = sig.evidence
    assert [e.link for e in ev][0] == "https://ted.europa.eu/en/notice/-/detail/102-2024"  # newest first
    assert all(e.source.licence is Licence.public and e.source.source_type == "ted:notice" for e in ev)
    assert all(e.observed_at.date() <= date(2025, 6, 30) for e in ev)
    assert "Snam Rete Gas S.p.A. (ITA) — Supply of hydrogen leak detectors" in ev[-1].snippet
    assert res.signal("procurement_buyers").value == 3 and "ITA, NLD" in res.signal("procurement_buyers").detail


def test_window_before_ted_coverage_is_not_measurable_and_never_zero():
    with pytest.raises(NotMeasurable):
        window(date(2016, 6, 1), 3, date(2016, 12, 1))
    start, end, shortened = window(date(2018, 3, 1), 3, date(2016, 12, 1))
    assert (start, end, shortened) == (date(2016, 12, 1), date(2018, 3, 1), True)
    s = _stream()
    assert s.run(PROFILE, as_of=date(2015, 1, 1)) is None and "not measurable" in s.last_note
    res = _stream(FakeTed([])).run(PROFILE, as_of=date(2018, 3, 1))
    assert "window shortened" in res.signal("public_procurement_notices").detail
    assert _stream().run(SimpleNamespace(query_terms=["x"]), as_of=date(2025, 1, 1)) is None


def test_total_beyond_what_was_read_is_said():
    res = _stream(FakeTed(total=640), fetch_limit=4).run(PROFILE, as_of=date(2025, 6, 30))
    assert "4 of 640 matching notices read" in res.signal("public_procurement_notices").detail


@pytest.mark.parametrize("name,research", [
    ("Uniwersytet Jagielloński", True), ("Πανεπιστήμιο Κύπρου", True), ("Vysoké učení technické v Brně", True),
    ("Università degli Studi di Padova", True), ("Consiglio Nazionale delle Ricerche - CNR", True),
    ("INL - International Iberian Nanotechnology Laboratory", True), ("Chalmers Tekniska Högskola AB", True),
    ("Snam Rete Gas S.p.A.", False), ("Comune di Milano", False), ("Ceadir Hospital", False),
    ("Azienda Ospedaliera Universitaria", False), ("Universitätsklinikum Ulm", False), ("Port of Rotterdam Authority", False),
])
def test_research_buyers_in_any_language_and_script(name, research):
    from forge.streams.s5_procurement import is_research_buyer

    assert is_research_buyer(name) is research


def test_parse_picks_english_title_and_any_buyer_language():
    n = parse_notice(_raw("1-2024", "2024-01-31", "Ville de Paris", title="Sensors"))
    assert (n.title, n.buyers, n.published, n.kind) == ("Sensors", ["Ville de Paris"], date(2024, 1, 31), "tender")
    assert parse_notice({"notice-type": "cn"}) is None


def test_live_client_posts_the_query_and_raises_on_http_error():
    class T:
        def __init__(self, status):
            self.status, self.sent = status, None

        def request(self, method, url, *, headers=None, data=None, timeout=30.0):
            self.sent = (method, url, json.loads(data))
            return HttpResponse(self.status, {}, json.dumps({"notices": NOTICES[:1], "totalNoticeCount": 9}).encode())

    t = T(200)
    out = LiveTedClient(t, base_url="https://ted.test/search").search("Q", limit=5)
    assert out.total == 9 and out.notices[0].number == "100-2023"
    assert t.sent[0] == "POST" and t.sent[2]["query"] == "Q" and t.sent[2]["limit"] == 5
    assert "buyer-name" in t.sent[2]["fields"]
    with pytest.raises(RuntimeError):
        LiveTedClient(T(400)).search("Q", limit=5)

    class Paged:
        def __init__(self):
            self.pages = []

        def request(self, method, url, *, headers=None, data=None, timeout=30.0):
            body = json.loads(data)
            self.pages.append(body["page"])
            n = max(0, min(body["limit"], 5 - (body["page"] - 1) * 2))
            raws = [_raw(f"{body['page']}{i}-2024", "2024-01-02", "Buyer SpA") for i in range(n)]
            return HttpResponse(200, {}, json.dumps({"notices": raws, "totalNoticeCount": 5}).encode())

    p = Paged()
    c = LiveTedClient(p)
    c.page_size = 2
    out = c.search("Q", limit=10)
    assert p.pages == [1, 2, 3] and len(out.notices) == 5 and out.total == 5


def _result(n):
    from forge.streams.base import SubSignal

    return StreamResult(STREAM, [SubSignal("public_procurement_notices", float(n), "d", [])])


def test_corroboration_and_scoring_are_positive_only():
    cfg = load_corroboration_config("config/corroboration.yaml")
    assert corroborate([], cfg).indicator("public_demand").level == "unknown"
    none = corroborate([_result(0)], cfg).indicator("public_demand")
    assert none.level == "none" and not none.favourable and "not evidence against" in none.basis
    assert corroborate([_result(3)], cfg).indicator("public_demand").favourable
    assert corroborate([_result(20)], cfg).indicator("public_demand").level == "strong"

    from forge.scoring import ScoringInputs, score_ventureability

    sc = load_scoring_config("config/scoring.yaml")
    asset = SimpleNamespace(legal_status=None, key_dates={}, asset_type="patent", owners=[], inventors=[],
                            co_owners=[], encumbrances=None, fee_status=None, claims_or_description="", abstract="",
                            title="t", id=None)

    def pull(results):
        return next(d for d in score_ventureability(ScoringInputs(asset, results), sc).dimensions
                    if d.dimension == "market_pull")

    assert pull([]).value is None
    assert pull([_result(0)]).value is None  # zero tenders adds no component, never lowers pull
    with_tenders = pull([_result(15)])
    assert with_tenders.value == pytest.approx(1.0) and "public_tenders=15" in with_tenders.rationale


def test_empty_s5_does_not_lower_stream_coverage():
    from forge.pipeline import _stream_coverage
    from forge.streams.base import EvidenceRecord, SourceSpec, SubSignal

    ev = EvidenceRecord("S3_roadmaps", 1.0, "x", SourceSpec("s3", Licence.public, "x"))
    s3 = StreamResult("S3_roadmaps", [SubSignal("industrial_regulatory_pull", 1, "d", [ev])])
    assert _stream_coverage([s3, _result(0)]) == 1.0
    assert _stream_coverage([s3, StreamResult("S4_taxonomy")]) == 0.5


def test_ted_client_switch(monkeypatch):
    from forge.seed import build_ted_client

    monkeypatch.setenv("FORGE_TED", "0")
    assert build_ted_client() is None
    monkeypatch.setenv("FORGE_TED", "1")
    assert isinstance(build_ted_client(), LiveTedClient)


def test_pipeline_persists_ted_evidence(session):
    from forge.db.models import Asset
    from forge.pipeline import Pipeline, PipelineConfig
    from forge.repository import get_evidence
    from forge.seed import seed_demo

    seed_demo(session, as_of=date(2025, 6, 30))
    asset = session.query(Asset).first()
    from forge.seed import OfflineProfilingProvider

    cfg = PipelineConfig.from_files(as_of=date(2025, 6, 30))

    fake = FakeTed()
    rep = Pipeline(cfg, OfflineProfilingProvider(), ted_client=fake).run(session, [asset.id])
    r = rep.results[0]
    assert fake.queries and any(s.stream == STREAM for s in r.stream_results), r.errors
    assert any(e.stream == STREAM and e.link.startswith("https://ted.europa.eu/") for e in get_evidence(session, asset.id))
    assert r.corroboration.indicator("public_demand").level in ("weak", "strong", "none")
