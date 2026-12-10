"""CSV import from the university's own systems (L1, the least standardised connector).

Two files, both exported from the TTO's systems as CSV:

* **portfolio** — one row per case (patent, result, software…) → ``asset``
  records, each field grounded to the import (rule 1: no source → no claim).
  Re-importing the same case reference UPDATES that asset (legal status and fees
  change over time); a publication number also links to an asset already
  ingested from EPO OPS. Changed fields get the new file as their source; the
  old provenance stays, so the audit trail shows where each value came from.
* **relationships** — research contracts, spin-offs, licences… → the
  Relationship Graph's Layer 1 ("registered"), with entity resolution on the
  company (registry id first, then normalised name). Columns that would carry
  personal data (email, phone, contact person) are refused: contacts go only to
  the restricted contact register (GDPR).

Every import is two steps: a **preview** that validates every row and says what
would be created, updated or left unchanged, then **apply**, which writes all
rows or none. Column names and value spellings are mapped in config/import.yaml
(rule 3), so a new IP-management system needs config, not code. In development
only synthetic/public data may be imported (rule 6).
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import ConfigError, _read_yaml
from .db.models import (
    Asset,
    AssetType,
    FieldProvenance,
    Licence,
    RelationshipType,
    Source,
    Strength,
)

KINDS = ("portfolio", "relationships")
IMPORT_SOURCE = "import:portfolio"
LIST_FIELDS = ("inventors", "owners", "co_owners", "classification_codes")
DATE_FIELDS = ("priority_date", "filing_date", "publication_date", "grant_date", "end_date", "licence_date")
TEXT_FIELDS = ("title", "abstract", "claims_or_description", "legal_status", "fee_status", "encumbrances")


class ImportError_(ValueError):
    """The file as a whole cannot be imported (format, permission, governance)."""


def _key(text: str) -> str:
    return re.sub(r"[\s._\-/]+", "", (text or "").strip().lower())


@dataclass(frozen=True)
class ImportConfig:
    list_separator: str
    date_formats: tuple[str, ...]
    max_bytes: int
    portfolio_columns: dict
    asset_types: dict
    default_asset_type: str
    relationship_columns: dict
    relationship_types: dict
    default_strength: str
    personal_data_columns: tuple[str, ...]


def load_import_config(path: str = "config/import.yaml") -> ImportConfig:
    data = _read_yaml(path)
    try:
        p, r = data["portfolio"], data["relationships"]
        cfg = ImportConfig(
            list_separator=str(data.get("list_separator", "|")),
            date_formats=tuple(data.get("date_formats") or ("%Y-%m-%d",)),
            max_bytes=int(data.get("max_bytes", 5_000_000)),
            portfolio_columns={k: [str(a) for a in v] for k, v in p["columns"].items()},
            asset_types={k: [str(a) for a in v] for k, v in (p.get("asset_types") or {}).items()},
            default_asset_type=str(p.get("default_asset_type", "patent")),
            relationship_columns={k: [str(a) for a in v] for k, v in r["columns"].items()},
            relationship_types={k: [str(a) for a in v] for k, v in (r.get("types") or {}).items()},
            default_strength=str(r.get("default_strength", "medium")),
            personal_data_columns=tuple(str(c) for c in r.get("personal_data_columns") or ()),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"import config is malformed: {exc}") from exc
    bad = [t for t in cfg.asset_types if t not in AssetType.__members__]
    if bad or cfg.default_asset_type not in AssetType.__members__:
        raise ConfigError(f"import config: unknown asset type(s) {bad or [cfg.default_asset_type]}")
    for column in ("reference", "title"):
        if column not in cfg.portfolio_columns:
            raise ConfigError(f"import config: portfolio needs a '{column}' column mapping")
    bad = [t for t in cfg.relationship_types if t != "licence" and t not in RelationshipType.__members__]
    if bad:
        raise ConfigError(f"import config: unknown relationship type(s) {bad}")
    if cfg.default_strength not in Strength.__members__:
        raise ConfigError(f"import config: default_strength must be weak, medium or strong")
    if "company" not in cfg.relationship_columns:
        raise ConfigError("import config: relationships need a 'company' column mapping")
    return cfg


# -- reading the file ----------------------------------------------------------
def read_csv(raw: bytes, cfg: ImportConfig) -> tuple[list[str], list[tuple[int, list[str]]], str]:
    """Decode (UTF-8 with or without BOM, else Windows-1252), detect the delimiter
    (comma, semicolon or tab) and return headers and (line number, cells) rows."""
    if not raw or not raw.strip():
        raise ImportError_("the file is empty")
    if len(raw) > cfg.max_bytes:
        raise ImportError_(f"the file is larger than {cfg.max_bytes // 1_000_000} MB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    first = text.splitlines()[0] if text.splitlines() else ""
    delimiter = max((",", ";", "\t"), key=first.count)
    if first.count(delimiter) == 0 and "," not in first:
        delimiter = ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    try:
        headers = [h.strip() for h in next(reader)]
    except StopIteration:
        raise ImportError_("the file has no header row")
    rows = []
    for cells in reader:
        if not any(c.strip() for c in cells):
            continue
        rows.append((reader.line_num, cells))
    if not rows:
        raise ImportError_("the file has a header but no rows")
    return headers, rows, delimiter


def map_headers(headers: list[str], aliases: dict) -> tuple[dict[str, int], list[str]]:
    """canonical field → column index (first alias found wins), plus unused headers."""
    index = {}
    for i, h in enumerate(headers):
        index.setdefault(_key(h), i)
    mapping: dict[str, int] = {}
    for canonical, names in aliases.items():
        for name in [canonical] + list(names):
            if _key(name) in index:
                mapping[canonical] = index[_key(name)]
                break
    used = set(mapping.values())
    return mapping, [h for i, h in enumerate(headers) if i not in used and h]


def _cell(cells: list[str], mapping: dict, name: str) -> str:
    i = mapping.get(name)
    return cells[i].strip() if i is not None and i < len(cells) else ""


def _split(value: str, cfg: ImportConfig, delimiter: str) -> list[str]:
    seps = [cfg.list_separator] + ([";"] if delimiter != ";" and cfg.list_separator != ";" else [])
    parts = [value]
    for sep in seps:
        parts = [p for chunk in parts for p in chunk.split(sep)]
    return [p.strip() for p in parts if p.strip()]


def parse_date(value: str, cfg: ImportConfig) -> date | None:
    for fmt in cfg.date_formats:
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unreadable date {value!r} (use YYYY-MM-DD or DD/MM/YYYY)")


def _lookup(value: str, table: dict) -> str | None:
    k = _key(value)
    for canonical, names in table.items():
        if k == _key(canonical) or k in {_key(n) for n in names}:
            return canonical
    return None


# -- the preview ---------------------------------------------------------------
@dataclass
class Issue:
    line: int | None  # None = about the whole file
    message: str
    level: str = "error"  # error | warning


@dataclass
class Row:
    line: int
    action: str  # create | update | unchanged | link
    label: str
    values: dict
    changes: list[str] = field(default_factory=list)
    target_id: object = None


@dataclass
class Preview:
    kind: str
    filename: str
    licence: str
    columns: dict[str, str]  # canonical → header in the file
    ignored: list[str]
    rows: list[Row] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def count(self, action: str) -> int:
        return sum(1 for r in self.rows if r.action == action)


def _check_licence(licence: str, gov, asset_type: str | None = None) -> None:
    """In development only synthetic/public data may enter (rule 6)."""
    from .governance import DataProtectionError, assert_storable

    if licence not in Licence.__members__:
        raise ImportError_(f"unknown licence {licence!r}")
    if licence.startswith("licensed"):
        raise ImportError_("a university export is internal data, not a licensed feed")
    if gov is None:
        return
    try:
        assert_storable(asset_type or "patent", licence, gov)
    except DataProtectionError as exc:
        raise ImportError_(f"{exc}. Real exports enter only in production_eu; in development import a "
                           "synthetic file with licence 'synthetic'.") from exc


def _existing_by_reference(session: Session, reference: str) -> Asset | None:
    row = session.execute(
        select(FieldProvenance.asset_id).join(Source, FieldProvenance.source_id == Source.id)
        .where(Source.source_type == IMPORT_SOURCE, Source.raw_ref == reference).limit(1)).first()
    return session.get(Asset, row[0]) if row else None


def _existing_by_publication(session: Session, publication: str) -> Asset | None:
    pub = re.sub(r"\s+", "", publication).upper()
    row = session.execute(
        select(FieldProvenance.asset_id).join(Source, FieldProvenance.source_id == Source.id)
        .where(Source.raw_ref.in_([f"epodoc:{pub}", f"docdb:{pub}"])).limit(1)).first()
    return session.get(Asset, row[0]) if row else None


def preview_portfolio(session: Session, raw: bytes, *, filename: str, licence: str, cfg: ImportConfig,
                      gov=None) -> Preview:
    _check_licence(licence, gov)
    headers, rows, delimiter = read_csv(raw, cfg)
    mapping, ignored = map_headers(headers, cfg.portfolio_columns)
    pv = Preview("portfolio", filename, licence, {k: headers[i] for k, i in mapping.items()}, ignored)
    for need in ("reference", "title"):
        if need not in mapping:
            pv.issues.append(Issue(None, f"no '{need}' column (accepted names: "
                                         f"{', '.join(cfg.portfolio_columns[need][:5])}…)"))
    if not pv.ok:
        return pv
    if ignored:
        pv.issues.append(Issue(None, "columns not used: " + ", ".join(ignored), "warning"))
    seen: dict[str, int] = {}
    for line, cells in rows:
        ref = _cell(cells, mapping, "reference")
        title = _cell(cells, mapping, "title")
        problems = []
        if not ref:
            problems.append("missing reference")
        elif ref in seen:
            problems.append(f"reference {ref} already on line {seen[ref]}")
        else:
            seen[ref] = line
        if not title:
            problems.append("missing title")
        raw_type = _cell(cells, mapping, "asset_type")
        asset_type = _lookup(raw_type, cfg.asset_types) if raw_type else cfg.default_asset_type
        if asset_type is None:
            problems.append(f"unknown type {raw_type!r}")
        values: dict = {"reference": ref, "asset_type": asset_type}
        for f_ in TEXT_FIELDS:
            values[f_] = _cell(cells, mapping, f_) or None
        for f_ in LIST_FIELDS:
            v = _cell(cells, mapping, f_)
            values[f_] = _split(v, cfg, delimiter) if v else None
        dates = {}
        for f_ in DATE_FIELDS:
            v = _cell(cells, mapping, f_)
            if v:
                try:
                    dates[f_] = parse_date(v, cfg).isoformat()
                except ValueError as exc:
                    problems.append(f"{f_.replace('_', ' ')}: {exc}")
        values["key_dates"] = dates or None
        values["publication_number"] = _cell(cells, mapping, "publication_number") or None
        if asset_type and gov is not None:
            try:
                _check_licence(licence, gov, asset_type)
            except ImportError_ as exc:
                problems.append(str(exc).split(". Real")[0])
        if problems:
            pv.issues.extend(Issue(line, p) for p in problems)
            continue
        if asset_type == "patent" and not dates.get("filing_date") and not dates.get("priority_date"):
            pv.issues.append(Issue(line, "no filing or priority date: renewal deadlines and patent age "
                                         "cannot be computed", "warning"))
        existing = _existing_by_reference(session, ref)
        via = "reference"
        if existing is None and values["publication_number"]:
            existing, via = _existing_by_publication(session, values["publication_number"]), "publication"
        if existing is None:
            pv.rows.append(Row(line, "create", title, values))
            continue
        changes = _diff(existing, values)
        if existing.asset_type.value != asset_type:
            pv.issues.append(Issue(line, f"reference {ref} is already a {existing.asset_type.value}; "
                                         f"the type is not changed by an import", "warning"))
        action = ("link" if via == "publication" else "update") if changes or via == "publication" else "unchanged"
        pv.rows.append(Row(line, action, title, values, changes, existing.id))
    return pv


def _diff(asset: Asset, values: dict) -> list[str]:
    changed = []
    for f_ in TEXT_FIELDS + LIST_FIELDS:
        new = values.get(f_)
        if new is not None and new != getattr(asset, f_):
            changed.append(f_)
    if values.get("key_dates"):
        merged = dict(asset.key_dates or {}, **values["key_dates"])
        if merged != (asset.key_dates or {}):
            changed.append("key_dates")
    return changed


def apply_portfolio(session: Session, pv: Preview, *, by: str) -> dict:
    """Write every row or none. Returns counts."""
    if not pv.ok:
        raise ImportError_("the preview has errors: fix the file and import again")
    stamp = datetime.now(timezone.utc)
    counts = {"created": 0, "updated": 0, "linked": 0, "unchanged": 0}
    try:
        for row in pv.rows:
            v = row.values
            source = Source(source_type=IMPORT_SOURCE, licence=Licence(pv.licence),
                            locator=f"{pv.filename}#{v['reference']} (line {row.line})",
                            raw_ref=v["reference"], retrieved_at=stamp)
            note = f"imported by {by}"
            if row.action == "create":
                asset = Asset(asset_type=AssetType(v["asset_type"]), source_layer="L1.import",
                              **{f_: v[f_] for f_ in TEXT_FIELDS + LIST_FIELDS}, key_dates=v["key_dates"])
                session.add(asset)
                session.add(source)
                for name in asset.populated_groundable_fields():
                    session.add(FieldProvenance(asset=asset, source=source, field_name=name, note=note))
                counts["created"] += 1
                continue
            if row.action == "unchanged":
                counts["unchanged"] += 1
                continue
            asset = session.get(Asset, row.target_id)
            for f_ in row.changes:
                if f_ == "key_dates":
                    asset.key_dates = dict(asset.key_dates or {}, **v["key_dates"])
                else:
                    setattr(asset, f_, v[f_])
            session.add(source)
            # the import reference is recorded even when only linked (no field changed)
            fields_ = row.changes or ["title"]
            for name in fields_:
                session.add(FieldProvenance(asset=asset, source=source, field_name=name,
                                            note=note + ("" if row.changes else " (linked by publication number)")))
            counts["linked" if row.action == "link" else "updated"] += 1
        session.commit()
    except Exception:
        session.rollback()
        raise
    return counts


# -- relationships (Layer 1) -----------------------------------------------------
def preview_relationships(session: Session, raw: bytes, *, filename: str, licence: str, cfg: ImportConfig,
                          gov=None) -> Preview:
    from .graph.entities import normalize_company_name
    from .graph.repository import _eq_or_null
    from .db.models import Company, Relationship

    _check_licence(licence, gov)
    headers, rows, delimiter = read_csv(raw, cfg)
    personal = [h for h in headers if _key(h) in {_key(c) for c in cfg.personal_data_columns}]
    mapping, ignored = map_headers(headers, cfg.relationship_columns)
    pv = Preview("relationships", filename, licence, {k: headers[i] for k, i in mapping.items()},
                 [h for h in ignored if h not in personal])
    if personal:
        pv.issues.append(Issue(None, "personal-data columns refused: " + ", ".join(personal) +
                               " — remove them from the file; contacts go only to the restricted "
                               "contact register (GDPR)"))
    if "company" not in mapping:
        pv.issues.append(Issue(None, "no 'company' column (accepted names: "
                                     f"{', '.join(cfg.relationship_columns['company'][:5])}…)"))
    if not pv.ok:
        return pv
    if pv.ignored:
        pv.issues.append(Issue(None, "columns not used: " + ", ".join(pv.ignored), "warning"))
    seen = {}
    for line, cells in rows:
        name = _cell(cells, mapping, "company")
        problems = []
        if not name:
            problems.append("missing company")
        raw_type = _cell(cells, mapping, "type")
        rtype = _lookup(raw_type, cfg.relationship_types) if raw_type else "other"
        if rtype is None:
            problems.append(f"unknown relationship type {raw_type!r}")
        topic = _cell(cells, mapping, "topic") or None
        if rtype == "licence":
            rtype, topic = "other", f"licence: {topic}" if topic else "licence"
        raw_strength = _cell(cells, mapping, "strength").lower() or cfg.default_strength
        if raw_strength not in Strength.__members__:
            problems.append(f"strength must be weak, medium or strong, not {raw_strength!r}")
        dates = {}
        for f_ in ("start_date", "end_date"):
            v = _cell(cells, mapping, f_)
            if v:
                try:
                    dates[f_] = parse_date(v, cfg).isoformat()
                except ValueError as exc:
                    problems.append(f"{f_.replace('_', ' ')}: {exc}")
        country = _cell(cells, mapping, "country").upper() or None
        if country and len(country) > 8:
            problems.append(f"country {country!r}: use a short code such as IT or DE")
        if problems:
            pv.issues.extend(Issue(line, p) for p in problems)
            continue
        ref = _cell(cells, mapping, "reference")
        norm = normalize_company_name(name)
        source_ref = f"import:{ref}" if ref else f"import:{norm}:{rtype}:{_key(topic or '')}"
        if source_ref in seen:
            pv.issues.append(Issue(line, f"same tie as line {seen[source_ref]}"))
            continue
        seen[source_ref] = line
        values = dict(company=name, registry_id=_cell(cells, mapping, "registry_id") or None, country=country,
                      sector=_cell(cells, mapping, "sector") or None, size=_cell(cells, mapping, "size") or None,
                      type=rtype, topic=topic, university_unit=_cell(cells, mapping, "university_unit") or None,
                      strength=raw_strength, source_ref=source_ref, **dates)
        company = None
        if values["registry_id"]:
            company = session.execute(select(Company).where(Company.registry_id == values["registry_id"])
                                      ).scalars().first()
        company = company or session.execute(select(Company).where(Company.normalized_name == norm)
                                             ).scalars().first()
        exists = company is not None and session.execute(select(Relationship.id).where(
            Relationship.company_id == company.id, Relationship.type == RelationshipType(rtype),
            _eq_or_null(Relationship.topic, topic), Relationship.source_ref == source_ref)).first()
        label = f"{name} · {rtype.replace('_', ' ')}" + (f" · {topic}" if topic else "")
        action = "unchanged" if exists else ("link" if company is not None else "create")
        pv.rows.append(Row(line, action, label, values, [], company.id if company else None))
    return pv


def apply_relationships(session: Session, pv: Preview, *, by: str) -> dict:
    from .graph.repository import add_relationship, resolve_company

    if not pv.ok:
        raise ImportError_("the preview has errors: fix the file and import again")
    counts = {"ties_created": 0, "companies_created": 0, "unchanged": 0}
    try:
        for row in pv.rows:
            v = row.values
            company, created = resolve_company(session, name=v["company"], registry_id=v["registry_id"],
                                               sector=v["sector"], size=v["size"], country=v["country"])
            counts["companies_created"] += int(created)
            _, new = add_relationship(session, company, type=RelationshipType(v["type"]), source_layer=1,
                                      university_unit=v["university_unit"], topic=v["topic"],
                                      start_date=v.get("start_date"), end_date=v.get("end_date"),
                                      strength=Strength(v["strength"]), source_ref=v["source_ref"])
            counts["ties_created" if new else "unchanged"] += 1
        session.commit()
    except Exception:
        session.rollback()
        raise
    return counts


def preview(session: Session, kind: str, raw: bytes, **kw) -> Preview:
    if kind == "portfolio":
        return preview_portfolio(session, raw, **kw)
    if kind == "relationships":
        return preview_relationships(session, raw, **kw)
    raise ImportError_(f"unknown import kind {kind!r}")


def apply(session: Session, pv: Preview, *, by: str) -> dict:
    return (apply_portfolio if pv.kind == "portfolio" else apply_relationships)(session, pv, by=by)
