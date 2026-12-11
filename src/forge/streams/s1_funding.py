"""S1 — funding flows (Dealroom/Crunchbase). LICENSED — built last.

Answers: "is capital flowing into this problem now?" by aggregating recent
funding rounds in the asset's problem space.

LICENCE SEPARATION (rule 5): this stream persists only DERIVED aggregates —
total funding, round count, the set of active investors — as evidence with a
``licensed_dealroom`` source and a pointer locator. The raw per-round records
(company, amount, per-round investors) are used only in memory to compute those
aggregates and are NEVER turned into evidence or stored; nothing here would
require republishing licensed raw records.

The analysis is deterministic and unit-tested with a fake client; the
Dealroom-backed client is network-isolated and reads its key from the
environment.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

from ..db.models import Licence
from ..enrichment.profiling import AssetProfile
from .base import EvidenceRecord, SourceSpec, StreamResult, SubSignal

STREAM = "S1_funding"
SOURCE_TYPE = "dealroom"
API_KEY_ENV = "FORGE_DEALROOM_API_KEY"


@dataclass
class FundingQuery:
    """A typed query object derived from one problem-space term."""

    term: str
    query: str


@dataclass
class FundingRound:
    """A single round — used IN MEMORY only; never persisted (licensed raw)."""

    org: str
    amount_eur: float | None = None
    year: int | None = None
    investors: list[str] = field(default_factory=list)


@dataclass
class FundingSearch:
    """Aggregates for a query. Only the aggregates leave this stream as evidence."""

    total_amount_eur: float
    round_count: int
    investors: list[str] = field(default_factory=list)  # derived, de-duplicated
    rounds: list[FundingRound] = field(default_factory=list)  # in-memory only


class S1Client(Protocol):
    def search_funding(self, query: str, *, years: list[int]) -> FundingSearch: ...


class S1FundingStream:
    """Build problem-space queries, fan out via an S1Client, emit DERIVED evidence."""

    def __init__(self, client: S1Client | None, *, config: dict, public_index=None) -> None:
        self.client = client
        self.public_index = public_index  # s1_public.PublicFundingIndex (CORDIS), optional
        self.public_config = dict(config.get("public", {}) or {})
        self.window = int(config.get("funding_window_years", 3))
        self.max_investors = int(config.get("max_investors", 10))

    def queries(self, profile: AssetProfile) -> list[FundingQuery]:
        return [FundingQuery(t, t) for t in profile.query_terms if t.strip()]

    def _years(self, as_of_year: int | None) -> list[int]:
        end = as_of_year or date.today().year
        return list(range(end - self.window + 1, end + 1))

    def run(self, profile: AssetProfile, *, as_of_year: int | None = None) -> StreamResult:
        result = StreamResult(stream=STREAM)
        queries = self.queries(profile)
        if not queries:
            return result

        years = self._years(as_of_year)
        combined = " ".join(q.query for q in queries)
        if self.public_index is not None:
            from .s1_public import public_funding_signals

            result.sub_signals.extend(public_funding_signals(
                self.public_index, combined, years=years, config=self.public_config, stream=STREAM))
        if self.client is None:
            return result
        search = self.client.search_funding(combined, years=years)

        # The provenance reflects the client: licensed Dealroom, or the synthetic
        # mock used by default (licence separation, rule 5).
        source_type = getattr(self.client, "source_type", SOURCE_TYPE)
        licence = getattr(self.client, "licence", Licence.licensed_dealroom)

        money_m = search.total_amount_eur / 1e6
        # Mock figures say so wherever they travel (brief, score rationale, LLM synthesis).
        tag = "[synthetic demo data] " if licence == Licence.synthetic else ""
        funding_ev = EvidenceRecord(
            stream=STREAM,
            match_strength=1.0,
            snippet=(
                f"{tag}€{money_m:.1f}M total funding across {search.round_count} rounds "
                f"({years[0]}-{years[-1]})"
            ),
            source=SourceSpec(source_type, licence, f"{source_type}:funding:{combined}"),
        )
        result.sub_signals.append(
            SubSignal(
                "funding_momentum",
                float(search.total_amount_eur),
                f"{tag}€{money_m:.1f}M across {search.round_count} rounds",
                [funding_ev],
            )
        )

        investors = search.investors[: self.max_investors]
        if investors:
            inv_ev = EvidenceRecord(
                stream=STREAM,
                match_strength=1.0,
                snippet=f"{tag}Active investors: " + ", ".join(investors),
                source=SourceSpec(
                    source_type, licence, f"{source_type}:investors:{combined}"
                ),
            )
            result.sub_signals.append(
                SubSignal(
                    "notable_investors",
                    float(len(investors)),
                    f"{tag}investors: " + ", ".join(investors),
                    [inv_ev],
                )
            )

        return result


def parse_funding(payload: bytes | str) -> FundingSearch:
    """Parse a Dealroom-shaped JSON response into aggregates (derived investors)."""
    data = json.loads(payload)
    rounds = [
        FundingRound(
            org=r.get("company", ""),
            amount_eur=r.get("amount_eur"),
            year=r.get("year"),
            investors=list(r.get("investors", [])),
        )
        for r in data.get("rounds", [])
    ]
    investors: list[str] = []
    for r in rounds:
        for inv in r.investors:
            if inv and inv not in investors:
                investors.append(inv)
    return FundingSearch(
        total_amount_eur=float(data.get("total_funding_eur", 0) or 0),
        round_count=int(data.get("round_count", len(rounds))),
        investors=investors,
        rounds=rounds,
    )


_MOCK_INVESTORS = (
    "Northbridge Ventures", "Helios Capital", "EU Deep-Tech Fund", "Kepler Partners",
    "Atlas Seed", "Meridian Growth", "Photon Ventures", "Greenfield Capital",
)


class MockS1Client:
    """Default S1Client: deterministic SYNTHETIC funding data, no licence needed.

    Lets the funding stream run out of the box (E5) without a Dealroom licence.
    Output is reproducible from the query and clearly marked synthetic (its
    evidence carries a ``synthetic`` licence and a ``mock:funding`` source), so it
    is never mistaken for licensed raw data (rule 5). Swapping in the real
    ``DealroomS1Client`` is a config/credential change.
    """

    source_type = "mock:funding"
    licence = Licence.synthetic

    def search_funding(self, query: str, *, years: list[int]) -> FundingSearch:
        import hashlib

        h = int(hashlib.sha256(query.strip().lower().encode()).hexdigest(), 16)
        total = float((h % 45 + 1) * 1_000_000)  # €1M–45M
        rounds = h % 6 + 1
        n_inv = h % 4  # 0–3 investors
        investors = [_MOCK_INVESTORS[(h >> (i * 5)) % len(_MOCK_INVESTORS)] for i in range(n_inv)]
        # De-duplicate while preserving order.
        seen: list[str] = []
        for inv in investors:
            if inv not in seen:
                seen.append(inv)
        return FundingSearch(total_amount_eur=total, round_count=rounds, investors=seen)


class DealroomS1Client:
    """S1Client backed by the licensed Dealroom API (network; key from env)."""

    def __init__(self, transport, *, base_url: str, api_key: str | None = None) -> None:
        self._transport = transport
        self._base = base_url.rstrip("/")
        self._key = api_key if api_key is not None else os.environ.get(API_KEY_ENV)

    def search_funding(self, query: str, *, years: list[int]) -> FundingSearch:
        if not self._key:
            raise RuntimeError(f"missing Dealroom credentials: set {API_KEY_ENV}")
        body = json.dumps({"keywords": query, "years": years}).encode()
        resp = self._transport.request(
            "POST",
            f"{self._base}/funding-rounds/search",
            headers={"Authorization": f"Token {self._key}", "Content-Type": "application/json"},
            data=body,
            timeout=30,
        )
        if resp.status != 200:
            raise RuntimeError(f"Dealroom error: HTTP {resp.status}")
        return parse_funding(resp.body)


# -- Crunchbase through an Apify scraper actor ----------------------------------
APIFY_TOKEN_ENV = "FORGE_APIFY_TOKEN"
APIFY_RUN_URL = "https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items"


def _first_key(item: dict, *keys: str):
    for k in keys:
        cur = item
        for part in k.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        if cur not in (None, "", [], {}):
            return cur
    return None


def _amount(value) -> tuple[float | None, str]:
    """(amount, currency) from 5000000, "$5M", "€1.2B", {"value": 5e6, "currency": "USD"}."""
    if isinstance(value, dict):
        amount = _first_key(value, "value_usd", "value", "amount")
        cur = "USD" if "value_usd" in value else str(value.get("currency") or "USD")
        a, _ = _amount(amount)
        return a, cur.upper()
    if isinstance(value, (int, float)):
        return float(value), "USD"
    if not isinstance(value, str):
        return None, "USD"
    import re as _re

    s = value.strip().upper()
    cur = "EUR" if ("€" in s or "EUR" in s) else "GBP" if ("£" in s or "GBP" in s) else "USD"
    m = _re.search(r"(\d[\d,]*(?:\.\d+)?)\s*([KMB])?", s.replace(" ", ""))
    if not m:
        return None, cur
    n = float(m.group(1).replace(",", ""))
    n *= {"K": 1e3, "M": 1e6, "B": 1e9}.get(m.group(2) or "", 1)
    return n, cur


def _year(value) -> int | None:
    import re as _re

    m = _re.search(r"(19|20)\d\d", str(value or ""))
    return int(m.group(0)) if m else None


def _names(value) -> list[str]:
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    out = []
    for v in value or []:
        name = v if isinstance(v, str) else _first_key(v, "name", "value", "investor_name", "identifier.value", "title")
        if name:
            out.append(str(name).strip())
    return out


def parse_crunchbase_items(items: list, *, years: list[int], fx: dict[str, float]) -> FundingSearch:
    """Aggregate scraped Crunchbase items (rounds, or companies with their rounds).

    Actors differ in shape, so keys are matched tolerantly. Items without a
    usable amount or outside the year window are ignored, never guessed.
    """
    rounds: list[FundingRound] = []

    def add(org, amount_raw, date_raw, investors_raw):
        amount, cur = _amount(amount_raw)
        year = _year(date_raw)
        if amount is None or year is None or year not in years:
            return
        rate = fx.get(cur, fx.get("USD", 1.0)) if cur != "EUR" else 1.0
        rounds.append(FundingRound(org=str(org or ""), amount_eur=amount * rate, year=year,
                                   investors=_names(investors_raw)))

    for it in items or []:
        if not isinstance(it, dict):
            continue
        org = _first_key(it, "funded_organization_identifier.value", "organization_name", "company_name",
                         "organization", "name")
        nested = _first_key(it, "funding_rounds", "fundingRounds", "rounds")
        if isinstance(nested, list):
            for r in nested:
                if isinstance(r, dict):
                    add(org, _first_key(r, "money_raised", "moneyRaised", "amount", "raised_amount"),
                        _first_key(r, "announced_on", "announcedOn", "date"),
                        _first_key(r, "investor_identifiers", "investors", "lead_investors"))
            continue
        add(org, _first_key(it, "money_raised", "moneyRaised", "amount", "raised_amount",
                            "last_funding_amount", "lastFundingAmount"),
            _first_key(it, "announced_on", "announcedOn", "date", "last_funding_at", "lastFundingDate"),
            _first_key(it, "investor_identifiers", "investors", "lead_investors", "leadInvestors"))

    investors: list[str] = []
    for r in rounds:
        for inv in r.investors:
            if inv not in investors:
                investors.append(inv)
    return FundingSearch(total_amount_eur=sum(r.amount_eur or 0 for r in rounds), round_count=len(rounds),
                         investors=investors, rounds=rounds)


class ApifyCrunchbaseS1Client:
    """S1Client reading Crunchbase rounds through an Apify scraper actor.

    Crunchbase forbids scraping in its terms; this client exists because the
    organisation chose to accept that risk, and it only runs when
    ``FORGE_APIFY_TOKEN`` and an actor are configured. Like Dealroom, only the
    aggregates leave this class (licence ``licensed_crunchbase``).
    """

    source_type = "crunchbase:apify"
    licence = Licence.licensed_crunchbase

    def __init__(self, transport, *, config: dict, token: str | None = None) -> None:
        self._transport = transport
        self._cfg = dict(config)
        self._token = token if token is not None else os.environ.get(APIFY_TOKEN_ENV)
        if not self._cfg.get("actor"):
            raise RuntimeError("set s1_funding.crunchbase_apify.actor in config/streams.yaml")

    def _input(self, query: str) -> dict:
        def fill(v):
            if isinstance(v, str):
                return v.replace("{query}", query)
            if isinstance(v, dict):
                return {k: fill(x) for k, x in v.items()}
            if isinstance(v, list):
                return [fill(x) for x in v]
            return v

        return fill(self._cfg.get("input") or {"searchQuery": "{query}"})

    def search_funding(self, query: str, *, years: list[int]) -> FundingSearch:
        if not self._token:
            raise RuntimeError(f"missing Apify token: set {APIFY_TOKEN_ENV}")
        import urllib.parse

        actor = urllib.parse.quote(str(self._cfg["actor"]).replace("/", "~"), safe="~")
        url = APIFY_RUN_URL.format(actor=actor) + f"?limit={int(self._cfg.get('max_items', 50))}"
        resp = self._transport.request(
            "POST", url,
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
            data=json.dumps(self._input(query)).encode(), timeout=int(self._cfg.get("timeout_seconds", 120)),
        )
        if resp.status not in (200, 201):
            raise RuntimeError(f"Apify error: HTTP {resp.status}")
        items = json.loads(resp.body or b"[]")
        fx = {"USD": float(self._cfg.get("usd_to_eur", 0.92)), "GBP": float(self._cfg.get("gbp_to_eur", 1.17))}
        return parse_crunchbase_items(items if isinstance(items, list) else [], years=years, fx=fx)
