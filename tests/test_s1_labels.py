"""S1 private half without a licence: the mock says it is synthetic; licence classes stay licensed."""

from forge.db.models import Licence, Source
from forge.streams.s1_funding import MockS1Client, S1FundingStream


def test_mock_funding_says_it_is_synthetic_everywhere():
    class P:
        query_terms = ["grid storage"]

    res = S1FundingStream(MockS1Client(), config={}).run(P(), as_of_year=2026)
    assert all(e.snippet.startswith("[synthetic demo data]") for e in res.evidence())
    assert res.signal("funding_momentum").detail.startswith("[synthetic demo data]")


def test_every_licensed_class_is_treated_as_licensed():
    for lic in (Licence.licensed_dealroom, Licence.licensed_patstat, Licence.licensed_crunchbase):
        assert Source(source_type="x", licence=lic, locator="y").is_licensed()
    assert not Source(source_type="x", licence=Licence.public, locator="y").is_licensed()
