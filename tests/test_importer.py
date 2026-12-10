"""CSV import: portfolio (assets) and relationships (graph Layer 1)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from forge.config import load_governance_config
from forge.db.models import Asset, AssetType, Licence, Company, FieldProvenance, Relationship, RelationshipType, Source
from forge.importer import (
    ImportError_,
    apply,
    load_import_config,
    map_headers,
    parse_date,
    preview,
    read_csv,
)

DOCS = Path(__file__).resolve().parents[1] / "docs" / "import"


@pytest.fixture(scope="module")
def cfg():
    return load_import_config()


@pytest.fixture(scope="module")
def gov():
    return load_governance_config("config/governance.yaml")


def _pv(session, kind, text, cfg, gov, licence="synthetic", name="file.csv"):
    raw = text.encode() if isinstance(text, str) else text
    return preview(session, kind, raw, filename=name, licence=licence, cfg=cfg, gov=gov)


# -- reading -------------------------------------------------------------------------
def test_delimiters_encodings_and_bom(cfg):
    for text in ("ref;title\nA;Uno\n", "ref,title\nA,Uno\n", "ref\ttitle\nA\tUno\n"):
        headers, rows, _ = read_csv(text.encode(), cfg)
        assert headers == ["ref", "title"] and rows[0][1] == ["A", "Uno"]
    headers, rows, _ = read_csv("﻿Ref;Titolo\nA;Perché\n".encode("utf-8"), cfg)
    assert headers[0] == "Ref" and rows[0][1][1] == "Perché"
    headers, rows, _ = read_csv("Ref;Titolo\nA;Perché\n".encode("cp1252"), cfg)  # Excel on Windows
    assert rows[0][1][1] == "Perché"


def test_blank_rows_skipped_and_empty_files_refused(cfg):
    _, rows, _ = read_csv(b"ref,title\n\nA,x\n,\nB,y\n", cfg)
    assert [line for line, _ in rows] == [3, 5]
    for raw in (b"", b"   \n", b"ref,title\n"):
        with pytest.raises(ImportError_):
            read_csv(raw, cfg)


def test_header_aliases_ignore_case_and_punctuation(cfg):
    mapping, ignored = map_headers(["Numero Pratica", "TITOLO", "Filing-Date", "Colour"], cfg.portfolio_columns)
    assert mapping == {"reference": 0, "title": 1, "filing_date": 2}
    assert ignored == ["Colour"]


def test_dates(cfg):
    assert parse_date("2020-05-04", cfg).isoformat() == "2020-05-04"
    assert parse_date("04/05/2020", cfg).isoformat() == "2020-05-04"  # day first
    assert parse_date("04.05.2020", cfg).isoformat() == "2020-05-04"
    with pytest.raises(ValueError):
        parse_date("May 2020", cfg)


# -- portfolio ---------------------------------------------------------------------
def test_example_portfolio_imports_grounded(session, cfg, gov):
    pv = _pv(session, "portfolio", (DOCS / "portfolio_example.csv").read_bytes(), cfg, gov,
             name="portfolio_example.csv")
    assert pv.ok, pv.issues
    assert pv.count("create") == 3
    counts = apply(session, pv, by="Giulia Bassi")
    assert counts["created"] == 3
    coating = session.execute(select(Asset).where(Asset.title.like("Self-healing%"))).scalar_one()
    assert coating.inventors == ["A. Rossi", "B. Neri"]
    assert coating.classification_codes == ["C09D 5/08", "C09D 7/40"]
    assert coating.key_dates == {"priority_date": "2019-03-12", "filing_date": "2020-03-11",
                                 "grant_date": "2022-06-01"}
    ker = session.execute(select(Asset).where(Asset.title.like("Digital twin%"))).scalar_one()
    assert ker.asset_type.value == "project_result"
    # rule 1: every populated field points to the file, line and reference
    for asset in (coating, ker):
        grounded = {p.field_name for p in asset.provenance}
        assert set(asset.populated_groundable_fields()) <= grounded
    src = coating.provenance[0].source
    assert src.source_type == "import:portfolio" and src.raw_ref == "SYN-2019-014"
    assert src.locator.startswith("portfolio_example.csv#SYN-2019-014")
    assert src.licence.value == "synthetic"


def test_errors_carry_line_numbers_and_block_everything(session, cfg, gov):
    text = ("ref;title;type;filing date\n"
            "A;Good one;patent;2020-01-01\n"
            ";No reference;patent;2020-01-01\n"
            "B;;patent;2020-01-01\n"
            "C;Bad type;spaceship;2020-01-01\n"
            "D;Bad date;patent;someday\n"
            "A;Duplicate;patent;2020-01-01\n")
    pv = _pv(session, "portfolio", text, cfg, gov)
    lines = {i.line: i.message for i in pv.errors}
    assert set(lines) == {3, 4, 5, 6, 7}
    assert "missing reference" in lines[3] and "missing title" in lines[4]
    assert "spaceship" in lines[5] and "someday" in lines[6] and "line 2" in lines[7]
    with pytest.raises(ImportError_):
        apply(session, pv, by="x")
    assert session.execute(select(Asset)).first() is None  # all or nothing


def test_missing_required_column(session, cfg, gov):
    pv = _pv(session, "portfolio", "title,owner\nX,Y\n", cfg, gov)
    assert not pv.ok and "reference" in pv.errors[0].message


def test_patent_without_dates_is_a_warning(session, cfg, gov):
    pv = _pv(session, "portfolio", "ref,title,colour\nA,X,red\n", cfg, gov)
    assert pv.ok
    assert any("filing or priority date" in w.message for w in pv.warnings)
    assert any("colour" in w.message for w in pv.warnings)


def test_reimport_updates_only_changed_fields_and_keeps_history(session, cfg, gov):
    first = "ref;title;legal status;fee status;filing date\nA;Sensor;pending;paid;2020-01-01\n"
    apply(session, _pv(session, "portfolio", first, cfg, gov, name="jan.csv"), by="x")
    again = _pv(session, "portfolio", first, cfg, gov, name="jan.csv")
    assert again.count("unchanged") == 1
    second = "ref;title;legal status;fee status;grant date\nA;Sensor;granted;paid;2022-02-02\n"
    pv = _pv(session, "portfolio", second, cfg, gov, name="mar.csv")
    assert pv.count("update") == 1 and pv.rows[0].changes == ["legal_status", "key_dates"]
    apply(session, pv, by="x")
    asset = session.execute(select(Asset)).scalar_one()
    assert asset.legal_status == "granted"
    assert asset.key_dates == {"filing_date": "2020-01-01", "grant_date": "2022-02-02"}  # merged
    sources = {p.source.locator.split("#")[0] for p in asset.provenance if p.field_name == "legal_status"}
    assert sources == {"jan.csv", "mar.csv"}  # the old source stays in the history
    assert session.query(Asset).count() == 1


def test_publication_number_links_an_epo_asset(session, cfg, gov):
    asset = Asset(asset_type=AssetType.patent, source_layer="L1.epo_ops", title="NV sensor")
    src = Source(source_type="epo_ops", licence=Licence.public, locator="EP1234567", raw_ref="epodoc:EP1234567")
    session.add_all([asset, src, FieldProvenance(asset=asset, source=src, field_name="title")])
    session.commit()
    pv = _pv(session, "portfolio", "ref;title;publication number;fees\nUNI-9;NV sensor;EP 1234567;paid\n",
             cfg, gov)
    assert pv.count("link") == 1 and pv.rows[0].target_id == asset.id
    counts = apply(session, pv, by="x")
    assert counts["linked"] == 1 and session.query(Asset).count() == 1
    session.refresh(asset)
    assert asset.fee_status == "paid"
    # next time the case reference alone finds it
    pv = _pv(session, "portfolio", "ref;title\nUNI-9;NV sensor\n", cfg, gov)
    assert pv.count("unchanged") == 1


def test_development_mode_refuses_real_exports_and_disclosures(session, cfg, gov):
    with pytest.raises(ImportError_, match="synthetic"):
        _pv(session, "portfolio", "ref,title\nA,X\n", cfg, gov, licence="internal")
    with pytest.raises(ImportError_):
        _pv(session, "relationships", "company\nAcme\n", cfg, gov, licence="internal")
    with pytest.raises(ImportError_):
        _pv(session, "portfolio", "ref,title\nA,X\n", cfg, gov, licence="licensed_dealroom")
    pv = _pv(session, "portfolio", "ref,title,type\nA,X,invention disclosure\n", cfg, gov)
    assert not pv.ok and "disclosure" in pv.errors[0].message


# -- relationships -------------------------------------------------------------------
def test_example_relationships_import_as_layer_1(session, cfg, gov):
    raw = (DOCS / "relationships_example.csv").read_bytes()
    pv = _pv(session, "relationships", raw, cfg, gov)
    assert pv.ok, pv.issues
    counts = apply(session, pv, by="x")
    assert counts == {"ties_created": 3, "companies_created": 3, "unchanged": 0}
    rels = session.execute(select(Relationship)).scalars().all()
    assert {r.source_layer for r in rels} == {1}
    by_company = {r.company.name: r for r in rels}
    water = by_company["Synthetic Water Utility S.p.A."]
    assert water.type == RelationshipType.research_contract and water.source_ref == "import:SYN-C-2021-001"
    assert water.company.registry_id == "IT00000000001" and water.start_date == "2021-01-15"
    lic = by_company["Example Coatings GmbH"]
    assert lic.type == RelationshipType.other and lic.topic.startswith("licence")
    # re-import converges
    again = _pv(session, "relationships", raw, cfg, gov)
    assert again.count("unchanged") == 3
    assert apply(session, again, by="x")["ties_created"] == 0


def test_relationships_resolve_existing_company(session, cfg, gov):
    session.add(Company(name="ACME S.p.A.", normalized_name="acme"))
    session.commit()
    pv = _pv(session, "relationships", "Azienda;Tipo;Oggetto\nAcme SpA;contratto;Sensors\n", cfg, gov)
    assert pv.count("link") == 1
    counts = apply(session, pv, by="x")
    assert counts["companies_created"] == 0 and session.query(Company).count() == 1


def test_personal_data_columns_are_refused(session, cfg, gov):
    pv = _pv(session, "relationships", "company,type,email,referente\nAcme,contract,a@b.c,Mario\n", cfg, gov)
    assert not pv.ok
    assert "email" in pv.errors[0].message and "referente" in pv.errors[0].message
    assert session.query(Company).count() == 0


def test_relationship_row_errors(session, cfg, gov):
    text = ("company,type,strength,start\n"
            ",contract,strong,2020-01-01\n"
            "Acme,friendship,strong,2020-01-01\n"
            "Acme,contract,huge,2020-01-01\n"
            "Acme,contract,strong,soon\n"
            "Beta,contract,,\n"
            "Beta,contract,,\n")
    pv = _pv(session, "relationships", text, cfg, gov)
    assert {i.line for i in pv.errors} == {2, 3, 4, 5, 7}
    assert pv.rows[0].values["strength"] == "medium"  # default from config


def test_cli_import_dry_run_and_apply(session, monkeypatch, capsys):
    from forge import cli

    monkeypatch.setenv("FORGE_ROLE", "tto")
    path = str(DOCS / "portfolio_example.csv")
    assert cli.main(["import", "portfolio", path, "--licence", "synthetic", "--dry-run"]) == 0
    assert "3 create" in capsys.readouterr().out
    assert session.query(Asset).count() == 0
    assert cli.main(["import", "portfolio", path, "--licence", "synthetic"]) == 0
    assert "3 created" in capsys.readouterr().out
    assert cli.main(["import", "portfolio", path]) == 1  # internal licence in development
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    assert cli.main(["import", "portfolio", path, "--licence", "synthetic"]) == 1
