"""S1 public half: EU R&I funding from the CORDIS open-data export (synthetic rows)."""

import zipfile

import pytest

from forge.db.models import Licence
from forge.streams.base import StreamResult
from forge.streams.s1_public import (
    PublicFundingIndex,
    load_corpus,
    load_index,
    public_funding_signals,
    read_cordis_export,
    write_corpus,
)

# Synthetic rows in the CORDIS project.csv layout (';', quoted, comma decimals).
CSV = (
    'id;acronym;status;title;startDate;endDate;totalCost;ecMaxContribution;legalBasis;topics;'
    'frameworkProgramme;masterCall;fundingScheme;objective;keywords\n'
    '"900001";"SOLIDBAT";"SIGNED";"Solid-state sodium batteries for grid storage";"2024-01-01";"2027-12-31";'
    '"4000000";"3999875,5";"HORIZON";"HORIZON-CL5";"HORIZON";"HORIZON-CL5-2023";"HORIZON-RIA";'
    '"Sulfide electrolyte cells for stationary grid storage, dendrite-free.";"battery; electrolyte"\n'
    '"900002";"GRIDCELL";"SIGNED";"Grid-scale battery storage with solid electrolytes";"2025-03-01";"2027-02-28";'
    '"2500000";"2500000";"HORIZON";"HORIZON-EIC";"HORIZON";"HORIZON-EIC-2024-ACCELERATOR";"HORIZON-EIC-ACC";'
    '"A startup scales solid electrolyte battery modules for grid storage.";""\n'
    '"900003";"OLDBAT";"CLOSED";"Battery storage for the grid, early work";"2019-01-01";"2021-12-31";'
    '"1000000";"1000000";"H2020";"";"H2020";"";"RIA";"Grid battery storage electrolyte study.";""\n'
    '"900004";"WHEAT";"SIGNED";"Drought-tolerant wheat varieties";"2024-05-01";"2028-04-30";'
    '"6000000";"6000000";"HORIZON";"";"HORIZON";"";"HORIZON-RIA";"Plant breeding for dry climates.";""\n'
)
CFG = {"top_k": 20, "min_score": 0.1}
YEARS = [2024, 2025, 2026]


@pytest.fixture
def index(tmp_path):
    return PublicFundingIndex(read_cordis_export(_write(tmp_path, CSV)))


def test_reads_the_cordis_csv_with_comma_decimals(tmp_path):
    projects = {p.id: p for p in read_cordis_export(_write(tmp_path, CSV))}
    assert projects["900001"].ec_eur == pytest.approx(3999875.5)
    assert projects["900002"].is_eic and not projects["900001"].is_eic
    assert projects["900003"].start_year == 2019


def _write(tmp_path, text):
    path = tmp_path / "project.csv"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_reads_the_official_zip_and_round_trips_the_corpus(tmp_path):
    z = tmp_path / "cordis-HORIZONprojects-csv.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("csv/project.csv", CSV)
        zf.writestr("csv/organization.csv", "id;name\n")
    projects = read_cordis_export(str(z))
    assert len(projects) == 4
    out = tmp_path / "corpus.jsonl.gz"
    write_corpus(projects, str(out))
    assert [p.id for p in load_corpus(str(out))] == [p.id for p in projects]
    assert load_index(str(out)) is load_index(str(out))  # cached
    assert load_index(str(tmp_path / "missing.gz")) is None


def test_rejects_a_zip_without_projects(tmp_path):
    z = tmp_path / "x.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("readme.txt", "nothing")
    with pytest.raises(ValueError, match="project.csv"):
        read_cordis_export(str(z))


def test_sums_recent_matching_projects_with_a_link_each(index):
    sigs = {s.name: s for s in public_funding_signals(
        index, "grid battery storage solid electrolyte", years=YEARS, config=CFG, stream="S1_funding")}
    total = sigs["public_funding_eu"]
    assert total.value == pytest.approx(3999875.5 + 2500000)  # 2019 project and wheat excluded
    assert "of which EIC €2.5M" in total.detail
    assert sigs["eic_funding_eu"].value == 2500000
    links = {e.link for e in total.evidence}
    assert links == {"https://cordis.europa.eu/project/id/900001", "https://cordis.europa.eu/project/id/900002"}
    assert all(e.source.licence is Licence.public for e in total.evidence)


def test_no_match_gives_no_signal(index):
    assert public_funding_signals(index, "quantum cryptography", years=YEARS, config=CFG, stream="S1") == []
    assert public_funding_signals(index, "", years=YEARS, config=CFG, stream="S1") == []


def test_stream_runs_on_public_data_alone_and_feeds_score_and_corroboration(index):
    from forge.config import load_corroboration_config, load_scoring_config
    from forge.scoring import ScoringInputs, score_ventureability
    from forge.streams.corroboration import corroborate
    from forge.streams.s1_funding import S1FundingStream

    stream = S1FundingStream(None, config={"funding_window_years": 3, "public": CFG}, public_index=index)
    res = _run(stream, ["grid battery storage", "solid electrolyte"])
    assert isinstance(res, StreamResult) and res.signal("funding_momentum") is None
    assert res.signal("public_funding_eu").value > 6e6
    corr = corroborate([res], load_corroboration_config("config/corroboration.yaml"))
    assert corr.indicator("public_capital").level == "weak"
    assert "public_capital" not in corr.agreements  # public money agrees only when strong

    class _A:
        legal_status = None
        key_dates = None
        classification_codes = None
        fee_status = None

    score = score_ventureability(ScoringInputs(_A(), [res]), load_scoring_config("config/scoring.yaml"))
    mp = next(d for d in score.dimensions if d.dimension == "market_pull")
    assert "eu_public=€6.5M" in mp.rationale


def _run(stream, terms):
    class P:
        query_terms = terms

    return stream.run(P(), as_of_year=2026)


def test_money_formats():
    from forge.streams.s1_public import _money

    assert _money("2499981,25") == pytest.approx(2499981.25)
    assert _money("1.234.567,89") == pytest.approx(1234567.89)
    assert _money("1,234,567.89") == pytest.approx(1234567.89)
    assert _money("2 500 000") == 2500000
    assert _money("") == 0 and _money(None) == 0 and _money("n/a") == 0


def test_pipeline_uses_the_corpus_when_it_is_loaded(tmp_path, monkeypatch):
    from forge.pipeline import Pipeline, PipelineConfig
    from forge.seed import OfflineProfilingProvider

    corpus = tmp_path / "c.jsonl.gz"
    write_corpus(read_cordis_export(_write(tmp_path, CSV)), str(corpus))
    cfg = PipelineConfig.from_files()
    cfg.streams.sections["s1_funding"] = {**cfg.streams.sections["s1_funding"],
                                          "public": {**CFG, "corpus_path": str(corpus)}}
    pipe = Pipeline(cfg, OfflineProfilingProvider())  # no private client at all
    assert pipe.s1_stream is not None and pipe.s1_stream.client is None
    cfg.streams.sections["s1_funding"]["public"]["corpus_path"] = str(tmp_path / "none.gz")
    assert Pipeline(cfg, OfflineProfilingProvider()).s1_stream is None


def test_cli_loads_a_local_export(tmp_path, monkeypatch, capsys):
    import shutil
    from pathlib import Path

    from forge import cli

    repo = Path(__file__).resolve().parents[1]
    (tmp_path / "config").mkdir()
    for name in ("streams.yaml", "governance.yaml"):
        shutil.copy(repo / "config" / name, tmp_path / "config" / name)
    src = _write(tmp_path, CSV)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["public-funding", "load", "--file", src]) == 0
    assert "4 projects (1 EIC)" in capsys.readouterr().out
    assert len(load_corpus("data/cordis_projects.jsonl.gz")) == 4


def test_streamed_zip_handles_quoted_multiline_fields_and_orgs(tmp_path):
    z = tmp_path / "cordis.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("project.csv", '"id";"acronym";"title";"startDate";"ecMaxContribution";"objective"\n'
                                   '"1";"A";"Blade inspection";"2022-01-01";"1000";"line one\nline two; with semicolon"\n'
                                   '"2";"B";"Battery";"2023-01-01";"2000";"cells"\n')
        zf.writestr("organization.csv", '"projectID";"name";"activityType";"country";"SME"\n'
                                        '"1";"Synthetic Drones SRL";"PRC";"IT";"true"\n"2";"Uni";"HES";"IT";"false"\n')
    ps = {p.id: p for p in read_cordis_export(str(z))}
    assert set(ps) == {"1", "2"} and "line two; with semicolon" in ps["1"].text
    assert [o["name"] for o in ps["1"].orgs] == ["Synthetic Drones SRL"] and ps["2"].orgs == []
    out = tmp_path / "c.jsonl.gz"
    write_corpus(list(ps.values()), str(out))
    assert out.exists() and not (tmp_path / "c.jsonl.gz.part").exists()
