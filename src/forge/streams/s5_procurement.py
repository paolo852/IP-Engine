"""S5 — public procurement: are public buyers paying for this problem now?

Free market-demand signal without a Dealroom licence. TED (Tenders Electronic
Daily, the EU Official Journal supplement) publishes every above-threshold public
tender in the EU/EEA, and its Search API (``api.ted.europa.eu/v3``) is open
without a key. FORGE asks it, with the asset's INDUSTRY terms (never the patent's
own words): "how many public buyers published a tender, a planned purchase or an
award on this problem in the last N years?"

What it is and is not
- It is **paid demand**: a contract notice means a buyer has a budget for it.
- It is only **public** demand above the EU thresholds — no tender is not evidence
  of no market, so the stream is *positive-only*: an empty result never counts
  against the asset (see ``POSITIVE_ONLY`` and pipeline coverage).
- Universities and research institutes buying instruments are the asset's own
  lineage, not a market: their notices are counted apart and left out of the
  signal (config ``research_buyer_markers``, all EU languages).
- The Search API covers notices published from December 2016. A window that
  starts earlier is shortened and says so; a window that ends earlier is "not
  measurable" (no result at all, never a zero).

Licence: TED content is reused under the Commission's reuse policy (Decision
2011/833/EU). Only derived counts and a short snippet per notice are stored, each
with its TED link (rule 7, like CORDIS).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Protocol

from ..db.models import Licence
from .base import EvidenceRecord, SourceSpec, StreamResult, SubSignal
import re

STREAM = "S5_procurement"
SOURCE_TYPE = "ted:notice"
NOTICE_URL = "https://ted.europa.eu/en/notice/-/detail/{number}"
DEFAULT_BASE_URL = "https://api.ted.europa.eu/v3/notices/search"
DEFAULT_COVERAGE_FROM = date(2016, 12, 1)
FIELDS = ["publication-number", "notice-type", "publication-date", "buyer-name",
          "buyer-country", "notice-title", "classification-cpv"]
# A stream whose silence is not evidence: an empty run does not lower coverage.
POSITIVE_ONLY = {STREAM}

# Word-start prefixes (≥ 6 letters) or whole words (shorter), any script:
# "universit" covers università / universität / universitet / universitatea …
DEFAULT_RESEARCH_BUYERS = (
    "universit", "uniwersyte", "univerz", "université", "universidad", "egyetem", "yliopisto",
    "sveučilišt", "πανεπιστ", "πολυτεχν", "högskola", "hogskola", "hochschule", "politecnic",
    "politechnik", "polytechn", "vysoké učení", "vysoká škola", "college", "école", "ecole",
    "akadem", "academy", "institut", "istituto", "instytut", "laborator", "labs", "fraunhofer",
    "max planck", "helmholtz", "cnrs", "csic", "cnr", "inria", "cea", "tno", "vtt", "research",
    "forschung", "ricerca", "recherche", "investigación", "onderzoek",
)


class NotMeasurable(Exception):
    """The window lies before the TED Search API coverage — say so, never zero."""


@dataclass
class Notice:
    number: str
    notice_type: str
    published: date | None
    buyers: list[str]
    countries: list[str]
    title: str
    cpv: list[str] = field(default_factory=list)

    @property
    def link(self) -> str:
        return NOTICE_URL.format(number=self.number)

    @property
    def kind(self) -> str:
        t = (self.notice_type or "").lower()
        if t.startswith("pin"):
            return "planned purchase"
        if t.startswith("can") or t.startswith("veat"):
            return "award"
        if t.startswith("cn"):
            return "tender"
        return "other"  # corrigendum, qualification system, … — not a purchase, never counted


@dataclass
class ProcurementSearch:
    total: int
    notices: list[Notice]


class TedClient(Protocol):
    def search(self, query: str, *, limit: int) -> ProcurementSearch: ...


# -- reading TED -------------------------------------------------------------------
def _pick(value, prefer=("ENG", "eng")) -> list[str]:
    """TED multilingual fields are {lang: text|[text]}; English first, else any."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value if v]
    if isinstance(value, dict):
        for key in prefer:
            if value.get(key):
                return _pick(value[key])
        for v in value.values():
            got = _pick(v)
            if got:
                return got
    return []


def _date(value) -> date | None:
    s = str(value or "")[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def parse_notice(raw: dict) -> Notice | None:
    number = str(raw.get("publication-number") or "").strip()
    if not number:
        return None
    titles = _pick(raw.get("notice-title"))
    return Notice(
        number=number,
        notice_type=str(raw.get("notice-type") or ""),
        published=_date(raw.get("publication-date")),
        buyers=list(dict.fromkeys(_pick(raw.get("buyer-name")))),
        countries=[str(c) for c in (raw.get("buyer-country") or []) if c],
        title=(titles[0] if titles else "").strip(),
        cpv=[str(c) for c in (raw.get("classification-cpv") or []) if c],
    )


def parse_search(payload: bytes | str) -> ProcurementSearch:
    data = json.loads(payload)
    notices = [n for n in (parse_notice(r) for r in data.get("notices") or [] if isinstance(r, dict)) if n]
    return ProcurementSearch(total=int(data.get("totalNoticeCount") or len(notices)), notices=notices)


class LiveTedClient:
    """TED Search API v3 (anonymous). Network only through an HttpTransport."""

    def __init__(self, transport, *, base_url: str = DEFAULT_BASE_URL, timeout: float = 30.0) -> None:
        self.transport = transport
        self.base_url = base_url
        self.timeout = timeout

    page_size = 250  # the API's largest page

    def search(self, query: str, *, limit: int) -> ProcurementSearch:
        """Up to ``limit`` notices, page by page; ``total`` is TED's full match count."""
        notices: list[Notice] = []
        total, page = 0, 1
        while len(notices) < limit:
            size = min(self.page_size, limit - len(notices))
            body = json.dumps({"query": query, "fields": FIELDS, "limit": size, "page": page}).encode()
            resp = self.transport.request("POST", self.base_url, data=body, timeout=self.timeout,
                                          headers={"Content-Type": "application/json", "Accept": "application/json"})
            if resp.status != 200:
                raise RuntimeError(f"TED search returned HTTP {resp.status}")
            got = parse_search(resp.body)
            total = got.total
            notices.extend(got.notices)
            if len(got.notices) < size or len(notices) >= total:
                break
            page += 1
        return ProcurementSearch(total=total, notices=notices[:limit])


# -- the query --------------------------------------------------------------------
def _clean_term(term: str) -> str:
    return " ".join(term.replace('"', " ").replace("\\", " ").split())


DEFAULT_SEARCH_FIELDS = ("title-proc", "description-proc")


def build_query(terms: list[str], start: date, end: date, *, max_terms: int = 6,
                fields=DEFAULT_SEARCH_FIELDS) -> str:
    """``(title-proc~("a") OR description-proc~("a") OR …) AND publication-date>=… AND …<=…``.

    Searching the procedure's title and description (not FT, the full text, which
    also matches incidental mentions) keeps the count to purchases ABOUT the term.
    TED rejects OR inside one ~(), so each term × field gets its own clause.
    """
    cleaned = list(dict.fromkeys(t for t in (_clean_term(x) for x in terms) if len(t) >= 3))[:max_terms]
    if not cleaned:
        return ""
    ft = " OR ".join(f'{f}~("{t}")' for t in cleaned for f in fields)
    return f"({ft}) AND publication-date>={start:%Y%m%d} AND publication-date<={end:%Y%m%d}"


def window(as_of: date, years: int, coverage_from: date) -> tuple[date, date, bool]:
    """(start, end, shortened). Raises NotMeasurable when the window ends before coverage."""
    end = as_of
    start = date(as_of.year - years + 1, 1, 1)
    if end < coverage_from:
        raise NotMeasurable(f"TED search covers notices from {coverage_from:%B %Y}; "
                            f"a window ending {end.isoformat()} is not measurable")
    if start < coverage_from:
        return coverage_from, end, True
    return start, end, False

# Buyers that count as a market even with a university in their name (a university
# hospital buys to treat patients, not to research).
DEFAULT_MARKET_OVERRIDES = (
    "hospital", "ospedal", "hôpital", "hopital", "krankenhaus", "klinikum", "szpital", "nemocnic",
    "νοσοκομ", "ziekenhuis", "sairaala", "sjukhus", "hospitalar", "kórház", "bolnic", "ospitali",
)


# -- research buyers ----------------------------------------------------------------
def _words(text: str) -> str:
    """Lowercase words in any script (Greek, Cyrillic, accents kept), space-padded."""
    return " " + " ".join(re.sub(r"[\W_]+", " ", (text or "").lower()).split()) + " "


def _hit(padded: str, markers) -> bool:
    for marker in markers:
        m = _words(marker).strip()
        if m and ((f" {m}" in padded) if len(m) >= 6 else (f" {m} " in padded)):
            return True
    return False


def is_research_buyer(name: str, markers=DEFAULT_RESEARCH_BUYERS, overrides=DEFAULT_MARKET_OVERRIDES) -> bool:
    """A marker of 6+ letters matches the start of a word (and following words);
    a shorter one (cnr, cea, tno …) only a whole word. Hospitals stay market buyers."""
    padded = _words(name)
    hospital = any((m := _words(o).strip()) and m in padded for o in overrides)  # anywhere: Universitätsklinikum
    return _hit(padded, markers) and not hospital


# -- the stream -------------------------------------------------------------------
class S5ProcurementStream:
    """Query TED with the profile's industry terms; emit derived, linked evidence."""

    def __init__(self, client: TedClient, *, config: dict) -> None:
        self.client = client
        self.years = int(config.get("window_years", 3))
        self.max_terms = int(config.get("max_terms", 6))
        self.search_fields = tuple(config.get("search_fields") or DEFAULT_SEARCH_FIELDS)
        self.fetch_limit = int(config.get("fetch_limit", 100))
        self.max_evidence = int(config.get("max_evidence", 10))
        cov = config.get("api_coverage_from")
        self.coverage_from = date.fromisoformat(str(cov)) if cov else DEFAULT_COVERAGE_FROM
        self.research_markers = tuple(config.get("research_buyer_markers") or DEFAULT_RESEARCH_BUYERS)
        self.market_overrides = tuple(config.get("market_buyer_overrides") or DEFAULT_MARKET_OVERRIDES)
        self.last_note: str | None = None

    def is_research_buyer(self, name: str) -> bool:
        return is_research_buyer(name, self.research_markers, self.market_overrides)

    def run(self, profile, *, as_of: date | None = None) -> StreamResult | None:
        """None when the window is not measurable (before TED coverage) or no terms."""
        as_of = as_of or date.today()
        try:
            start, end, shortened = window(as_of, self.years, self.coverage_from)
        except NotMeasurable as exc:
            self.last_note = str(exc)
            return None
        query = build_query(list(profile.query_terms), start, end, max_terms=self.max_terms,
                            fields=self.search_fields)
        if not query:
            self.last_note = "no industry terms to search TED with"
            return None
        search = self.client.search(query, limit=self.fetch_limit)
        # Never trust the remote filter alone: the window is re-checked here (as-of safety).
        dated = [n for n in search.notices if n.published and start <= n.published <= end and n.kind != "other"]
        market = [n for n in dated if n.buyers and not all(self.is_research_buyer(b) for b in n.buyers)]
        research = [n for n in dated if n.buyers and n not in market]
        self.last_note = None
        return self._result(market, research, search.total, len(search.notices), start, end, shortened)

    def _result(self, market, research, total, fetched, start, end, shortened) -> StreamResult:
        result = StreamResult(stream=STREAM)
        span = f"{start.isoformat()} to {end.isoformat()}"
        notes = []
        if shortened:
            notes.append(f"window shortened to TED search coverage ({self.coverage_from:%b %Y})")
        if research:
            notes.append(f"{len(research)} notice(s) by universities/research bodies left out")
        if total > fetched:
            notes.append(f"{fetched} of {total} matching notices read")
        tail = ("; " + "; ".join(notes)) if notes else ""
        market.sort(key=lambda n: n.published or date.min, reverse=True)
        evidence = [self._evidence(n) for n in market[: self.max_evidence]]
        kinds = {}
        for n in market:
            kinds[n.kind] = kinds.get(n.kind, 0) + 1
        mix = ", ".join(f"{v} {k}{'s' if v != 1 else ''}" for k, v in sorted(kinds.items()))
        result.sub_signals.append(SubSignal(
            "public_procurement_notices", float(len(market)),
            f"{len(market)} public-buyer notice(s) on TED, {span}" + (f" ({mix})" if mix else "") + tail,
            evidence))
        buyers = sorted({b for n in market for b in n.buyers[:1]})
        countries = sorted({c for n in market for c in n.countries})
        result.sub_signals.append(SubSignal(
            "procurement_buyers", float(len(buyers)),
            f"{len(buyers)} distinct public buyer(s) in {len(countries)} countr{'y' if len(countries) == 1 else 'ies'}"
            + (f": {', '.join(countries[:8])}" if countries else ""),
            evidence[:3]))
        return result

    def _evidence(self, n: Notice) -> EvidenceRecord:
        buyer = n.buyers[0] if n.buyers else "unknown buyer"
        where = f" ({', '.join(n.countries)})" if n.countries else ""
        title = n.title if len(n.title) <= 160 else n.title[:157] + "..."
        when = n.published.isoformat() if n.published else "undated"
        return EvidenceRecord(
            stream=STREAM,
            match_strength=1.0,
            snippet=f"TED {n.kind} {n.number}, published {when}: {buyer}{where} — {title}",
            source=SourceSpec(SOURCE_TYPE, Licence.public, n.link),
            link=n.link,
            observed_at=datetime(n.published.year, n.published.month, n.published.day) if n.published else None,
        )
