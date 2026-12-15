"""S1 (public) — EU research & innovation funding in the asset's problem space.

The private-capital half of S1 (Dealroom / Crunchbase) needs a licence. This half
is free: CORDIS publishes every Horizon Europe project (title, objective,
keywords, start date, EU contribution, funding scheme) as open data under
CC BY 4.0. FORGE loads that export once into a compact local corpus and asks:
"how much EU money went into projects on this problem in the last N years, and
how much of it through the EIC (the EU's deep-tech, closest-to-market scheme)?"

It is a different signal from private capital — public R&I money says the EU
treats the problem as a priority, not that customers are paying — so it is kept
as its own sub-signal (``public_funding_eu``) and never added to the private
``funding_momentum``.

Grounding: the aggregate is backed by one evidence record per contributing
project, each with its CORDIS link, so every euro in the total can be traced.
Everything is deterministic and offline once the export is loaded.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import math
import os
import re
import zipfile
from array import array
from dataclasses import asdict, dataclass, field
from typing import Iterable

from ..db.models import Licence
from .base import EvidenceRecord, SourceSpec, SubSignal
from .retrieval import tokenize

SOURCE_TYPE = "cordis:funding"
PROJECT_URL = "https://cordis.europa.eu/project/id/{id}"
# Official CORDIS open-data exports (CC BY 4.0). Horizon Europe by default.
DEFAULT_EXPORT_URL = "https://cordis.europa.eu/data/cordis-HORIZONprojects-csv.zip"
_TEXT_CHARS = 700  # title + keywords + the start of the objective: enough to match, small to hold


@dataclass
class PublicProject:
    id: str
    acronym: str
    title: str
    start: str | None  # ISO date
    ec_eur: float
    scheme: str  # fundingScheme / masterCall, e.g. "HORIZON-EIC"
    programme: str
    text: str
    # For-profit participants (CORDIS activityType PRC): [{id, name, country, sme, role}].
    # Company level only — no street, contact form or person (rule 6 / GDPR).
    orgs: list = field(default_factory=list)

    @property
    def is_eic(self) -> bool:
        return "EIC" in self.scheme.upper()

    @property
    def start_year(self) -> int | None:
        return int(self.start[:4]) if self.start and self.start[:4].isdigit() else None


# -- reading the CORDIS export ---------------------------------------------------
def _money(value) -> float:
    """CORDIS writes amounts as '2499981,25', '2499981.25' or '2 499 981'."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    s = re.sub(r"[\s€]", "", str(value))
    if not s:
        return 0.0
    if "," in s and "." in s:  # 1.234.567,89 or 1,234,567.89
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".") if len(s.rsplit(",", 1)[1]) <= 2 else s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return 0.0


def _iso(value) -> str | None:
    m = re.match(r"(\d{4}-\d{2}-\d{2})", str(value or ""))
    return m.group(1) if m else None


def _project(row: dict) -> PublicProject | None:
    get = lambda *keys: next((row[k] for k in keys if row.get(k) not in (None, "")), "")  # noqa: E731
    pid = str(get("id", "projectID", "rcn")).strip()
    title = str(get("title")).strip()
    if not pid or not title:
        return None
    keywords = get("keywords", "topics")
    if isinstance(keywords, list):
        keywords = " ".join(map(str, keywords))
    text = " ".join([title, str(keywords), str(get("objective", "teaser"))])[:_TEXT_CHARS]
    return PublicProject(
        id=pid,
        acronym=str(get("acronym")).strip(),
        title=title,
        start=_iso(get("startDate", "start_date")),
        ec_eur=_money(get("ecMaxContribution", "ecContribution", "ec_max_contribution")),
        scheme=" ".join(str(x) for x in (get("fundingScheme"), get("masterCall")) if x),
        programme=str(get("frameworkProgramme")).strip(),
        text=text,
    )


def _sniff_delimiter(sample: str) -> str:
    return ";" if sample.count(";") >= sample.count(",") else ","


def _rows_from_csv(raw: bytes) -> Iterable[dict]:
    text = raw.decode("utf-8-sig", errors="replace")
    csv.field_size_limit(10_000_000)
    return csv.DictReader(io.StringIO(text), delimiter=_sniff_delimiter(text[:2000]))


def _stream_csv(binary) -> Iterable[dict]:
    """Rows of a CSV read from a binary stream one at a time (bounded memory: the
    CORDIS files are ~60 MB each and the web host has 512 MB)."""
    text = io.TextIOWrapper(binary, encoding="utf-8-sig", errors="replace", newline="")
    first = text.readline()
    csv.field_size_limit(10_000_000)
    reader = csv.reader(text, delimiter=_sniff_delimiter(first))
    header = next(csv.reader([first], delimiter=_sniff_delimiter(first)), [])
    for values in reader:
        yield dict(zip(header, values))


def _rows_from_json(raw: bytes) -> Iterable[dict]:
    data = json.loads(raw.decode("utf-8-sig"))
    if isinstance(data, dict):
        data = data.get("projects") or data.get("results") or []
    return [d for d in data if isinstance(d, dict)]


def _zip_rows(zf: zipfile.ZipFile, name: str) -> Iterable[dict]:
    if name.lower().endswith(".json"):
        return _rows_from_json(zf.read(name))
    return _stream_csv(zf.open(name))


def read_cordis_export(path: str) -> list[PublicProject]:
    """Projects from a CORDIS export: the official zip, its project.csv / .json.

    The zip is read member by member and each CSV row by row, so memory stays well
    under the web host's limit; only the compact project records are kept."""
    out: dict[str, PublicProject] = {}
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            names = [n for n in zf.namelist() if re.search(r"(^|/)project\.(csv|json)$", n, re.I)]
            if not names:
                raise ValueError("the zip has no project.csv / project.json (is it a CORDIS projects export?)")
            for row in _zip_rows(zf, names[0]):
                p = _project(row)
                if p is not None:
                    out[p.id] = p
            if out:
                orgs = [n for n in zf.namelist() if re.search(r"(^|/)organi[sz]ation\.(csv|json)$", n, re.I)]
                for row in (_zip_rows(zf, orgs[0]) if orgs else []):
                    o = _org(row)
                    if o is not None and o[0] in out and o[1] not in out[o[0]].orgs:
                        out[o[0]].orgs.append(o[1])
    else:
        with open(path, "rb") as fh:
            raw = fh.read()
        rows = _rows_from_json(raw) if path.lower().endswith(".json") else _rows_from_csv(raw)
        for row in rows:
            p = _project(row)
            if p is not None:
                out[p.id] = p
    if not out:
        raise ValueError("no projects found (expected columns id, title, startDate, ecMaxContribution, objective)")
    return list(out.values())


def _org(row: dict) -> tuple[str, dict] | None:
    """A for-profit participant of a project (CORDIS organization file), company level only."""
    get = lambda *keys: str(next((row[k] for k in keys if row.get(k) not in (None, "")), "")).strip()  # noqa: E731
    if get("activityType").upper() != "PRC":
        return None
    pid, name = get("projectID", "projectId"), get("name", "legalName")
    if not pid or not name:
        return None
    return pid, {"id": get("organisationID", "organizationID", "id"), "name": name,
                 "country": get("country")[:2].upper() or None,
                 "sme": get("SME", "sme").lower() in ("true", "1", "yes"), "role": get("role").lower() or None}


def write_corpus(projects: list[PublicProject], path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.part"
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        for p in projects:
            fh.write(json.dumps(asdict(p), ensure_ascii=False) + "\n")
    os.replace(tmp, path)  # atomic: a reader never sees a half-written corpus


def load_corpus(path: str) -> list[PublicProject]:
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as fh:
        return [PublicProject(**json.loads(line)) for line in fh if line.strip()]


# -- matching ------------------------------------------------------------------
class PublicFundingIndex:
    """Compact TF-IDF inverted index (the S3 retriever's maths, memory-light)."""

    def __init__(self, projects: list[PublicProject]) -> None:
        self.projects = projects
        ids: dict[str, array] = {}
        counts: dict[str, array] = {}
        for i, p in enumerate(projects):
            seen: dict[str, int] = {}
            for tok in tokenize(p.text):
                seen[tok] = seen.get(tok, 0) + 1
            for tok, c in seen.items():
                if tok not in ids:
                    ids[tok], counts[tok] = array("i"), array("f")
                ids[tok].append(i)
                counts[tok].append(c)
        n = len(projects)
        self._idf = {t: math.log((n + 1) / (len(a) + 1)) + 1.0 for t, a in ids.items()}
        norms = [0.0] * n
        for tok, cs in counts.items():
            idf = self._idf[tok]
            for k, i in enumerate(ids[tok]):
                cs[k] *= idf  # count -> tf-idf weight, in place
                norms[i] += cs[k] * cs[k]
        self._post = {t: (ids[t], counts[t]) for t in ids}
        self._norms = [math.sqrt(x) or 1.0 for x in norms]

    def query(self, text: str) -> list[tuple[PublicProject, float]]:
        q: dict[str, int] = {}
        for tok in tokenize(text):
            if tok in self._idf:
                q[tok] = q.get(tok, 0) + 1
        if not q:
            return []
        qv = {t: c * self._idf[t] for t, c in q.items()}
        qn = math.sqrt(sum(w * w for w in qv.values())) or 1.0
        acc: dict[int, float] = {}
        for tok, qw in qv.items():
            ids, ws = self._post[tok]
            for i, w in zip(ids, ws):
                acc[i] = acc.get(i, 0.0) + qw * w
        hits = [(self.projects[i], dot / (qn * self._norms[i])) for i, dot in acc.items()]
        hits.sort(key=lambda h: (-h[1], h[0].id))
        return hits


_CACHE: dict[tuple[str, float], PublicFundingIndex] = {}


def load_index(path: str | None) -> PublicFundingIndex | None:
    """The index for the corpus at ``path``, or None when it has not been loaded yet."""
    if not path or not os.path.exists(path):
        return None
    key = (os.path.abspath(path), os.path.getmtime(path))
    if key not in _CACHE:
        _CACHE.clear()
        _CACHE[key] = PublicFundingIndex(load_corpus(path))
    return _CACHE[key]


# -- the signal ----------------------------------------------------------------
def public_funding_signals(index: PublicFundingIndex, query: str, *, years: list[int],
                           config: dict, stream: str) -> list[SubSignal]:
    """``public_funding_eu`` (and ``eic_funding_eu``) from the projects matching the query."""
    top_k = int(config.get("top_k", 20))
    min_score = float(config.get("min_score", 0.12))
    window = set(years)
    matches = [(p, s) for p, s in index.query(query) if s >= min_score and p.start_year in window][:top_k]
    if not matches:
        return []
    total = sum(p.ec_eur for p, _ in matches)
    eic = [(p, s) for p, s in matches if p.is_eic]
    eic_total = sum(p.ec_eur for p, _ in eic)
    span = f"{years[0]}-{years[-1]}"

    def ev(p: PublicProject, s: float) -> EvidenceRecord:
        name = f"{p.acronym} — {p.title}" if p.acronym else p.title
        return EvidenceRecord(
            stream=stream, match_strength=round(min(s, 1.0), 3),
            snippet=f"EU project {name} (start {p.start}, EU contribution €{p.ec_eur / 1e6:.2f}M"
                    f"{', EIC' if p.is_eic else ''})",
            source=SourceSpec(SOURCE_TYPE, Licence.public, PROJECT_URL.format(id=p.id)),
            link=PROJECT_URL.format(id=p.id),
        )

    evidence = [ev(p, s) for p, s in matches]
    signals = [SubSignal(
        "public_funding_eu", float(total),
        f"€{total / 1e6:.1f}M EU R&I funding across {len(matches)} matching projects ({span})"
        + (f", of which EIC €{eic_total / 1e6:.1f}M" if eic else ""),
        evidence)]
    if eic:
        signals.append(SubSignal(
            "eic_funding_eu", float(eic_total),
            f"€{eic_total / 1e6:.1f}M through the EIC in {len(eic)} projects ({span})",
            [e for e, (p, _) in zip(evidence, matches) if p.is_eic]))
    return signals
