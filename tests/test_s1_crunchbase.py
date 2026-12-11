"""Crunchbase through an Apify actor: aggregates only, tolerant parsing, opt-in."""

import json

import pytest

from forge.connectors.http import HttpResponse
from forge.db.models import Licence
from forge.streams.s1_funding import ApifyCrunchbaseS1Client, S1FundingStream, parse_crunchbase_items

YEARS = [2024, 2025, 2026]
FX = {"USD": 0.9, "GBP": 1.2}


def test_parses_rounds_in_the_shapes_actors_return():
    items = [
        {"funded_organization_identifier": {"value": "Invented Cells"}, "money_raised": {"value_usd": 10_000_000},
         "announced_on": "2025-04-02", "investor_identifiers": [{"value": "Fund A"}, {"value": "Fund B"}]},
        {"name": "Synthetic Grid Ltd", "funding_rounds": [
            {"money_raised": "€2.5M", "announced_on": "2024-11-01", "investors": "Fund B, Fund C"},
            {"money_raised": "$1M", "announced_on": "2018-01-01"}]},  # outside the window
        {"company_name": "No Amount Srl", "announced_on": "2025-01-01"},  # no amount: ignored, never guessed
        {"organization_name": "Pounds Plc", "amount": "£1,000,000", "date": "2026"},
        "junk",
    ]
    res = parse_crunchbase_items(items, years=YEARS, fx=FX)
    assert res.round_count == 3
    assert res.total_amount_eur == pytest.approx(9_000_000 + 2_500_000 + 1_200_000)
    assert res.investors == ["Fund A", "Fund B", "Fund C"]


class _T:
    def __init__(self, status=200, body=b"[]"):
        self.status, self.body, self.calls = status, body, []

    def request(self, method, url, *, headers=None, data=None, timeout=None):
        self.calls.append((method, url, headers, json.loads(data)))
        return HttpResponse(self.status, {}, self.body)


def test_client_calls_the_actor_and_stream_stores_only_aggregates():
    body = json.dumps([{"name": "Invented Cells", "money_raised": 5_000_000, "announced_on": "2025-02-02",
                        "investors": ["Fund A"]}]).encode()
    t = _T(body=body)
    client = ApifyCrunchbaseS1Client(t, token="tok", config={
        "actor": "someone/crunchbase-scraper", "usd_to_eur": 0.9, "input": {"searchQuery": "{query}", "max": 5}})
    stream = S1FundingStream(client, config={"funding_window_years": 3})

    class P:
        query_terms = ["grid storage"]

    res = stream.run(P(), as_of_year=2026)
    method, url, headers, payload = t.calls[0]
    assert url.startswith("https://api.apify.com/v2/acts/someone~crunchbase-scraper/run-sync-get-dataset-items")
    assert headers["Authorization"] == "Bearer tok" and "tok" not in url
    assert payload == {"searchQuery": "grid storage", "max": 5}
    ev = res.evidence()
    assert {e.source.licence for e in ev} == {Licence.licensed_crunchbase}
    assert res.signal("funding_momentum").value == pytest.approx(4_500_000)
    assert not any("Invented Cells" in e.snippet for e in ev)  # per-company raw rows never stored


def test_client_needs_an_actor_and_a_token(monkeypatch):
    monkeypatch.delenv("FORGE_APIFY_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="actor"):
        ApifyCrunchbaseS1Client(_T(), config={"actor": ""})
    c = ApifyCrunchbaseS1Client(_T(), config={"actor": "a~b"})
    with pytest.raises(RuntimeError, match="FORGE_APIFY_TOKEN"):
        c.search_funding("x", years=YEARS)
    with pytest.raises(RuntimeError, match="HTTP 402"):
        ApifyCrunchbaseS1Client(_T(status=402), token="t", config={"actor": "a~b"}).search_funding("x", years=YEARS)


def test_crunchbase_is_treated_as_licensed():
    from forge.db.models import Source

    assert Source(source_type="x", licence=Licence.licensed_crunchbase, locator="y").is_licensed()


def test_mock_funding_says_it_is_synthetic_everywhere():
    from forge.streams.s1_funding import MockS1Client

    class P:
        query_terms = ["grid storage"]

    res = S1FundingStream(MockS1Client(), config={}).run(P(), as_of_year=2026)
    assert all(e.snippet.startswith("[synthetic demo data]") for e in res.evidence())
    assert res.signal("funding_momentum").detail.startswith("[synthetic demo data]")
