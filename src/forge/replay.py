"""Re-query the market streams as they stood at a past date (reliability plan T31b).

T31a left out every stored stream record retrieved after the cut-off, so a past run
usually had no market signal. Here the streams are queried AGAIN, with each source
filtered to the cut-off:

* S1 public funding (CORDIS): only projects whose START is on or before the date;
* S2 patents (EPO OPS, when a key is configured): neighbours with ``pd<=date`` in the
  query, filing counts for years up to the date, forward citations published by then;
* S3 roadmaps / standards / regulations: only documents with a publication date on or
  before the cut-off (undated corpus entries are left out);
* S4 EU taxonomy: deterministic on the terms — admitted, but marked as today's taxonomy.

The queries are formed from the asset's stored profile (industry terms). That profile
was written by a language model, possibly after the date: it is listed in the manifest
as a contamination risk, never hidden. Synthetic (mock) funding is never replayed.
Every replayed record goes into the run's ledger with its date.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace


def profile_view(row):
    """The stored profile as the streams read it (query terms, problem, solution, applications)."""
    apps = [SimpleNamespace(value=a, industry_terms=[]) for a in (row.applications or [])]
    for a in row.candidate_applications or []:
        apps.append(SimpleNamespace(value=a.get("application", ""), industry_terms=a.get("industry_terms") or []))
    return SimpleNamespace(query_terms=list(row.query_terms or []), problem=SimpleNamespace(value=row.problem),
                           solution=SimpleNamespace(value=row.solution), applications=apps,
                           technology_summary=row.technology_summary or "")


def _iso(d) -> str | None:
    s = str(d or "")[:10]
    try:
        date.fromisoformat(s)
        return s
    except ValueError:
        return None


class DatedPublicIndex:
    """A CORDIS index that only answers with projects started on or before ``as_of``."""

    def __init__(self, index, as_of: date):
        self.index, self.as_of = index, as_of
        self.left_out_later = 0
        self.left_out_undated = 0

    def query(self, text: str):
        out = []
        for p, s in self.index.query(text):
            start = _iso(p.start)
            if start is None:
                self.left_out_undated += 1
            elif date.fromisoformat(start) > self.as_of:
                self.left_out_later += 1
            else:
                out.append((p, s))
        return out


class DatedS2Client:
    """An S2 client that cannot see patents published after ``as_of``."""

    def __init__(self, client, as_of: date):
        self.client, self.as_of = client, as_of
        self.citations_left_out = 0
        self._pd = as_of.strftime("%Y%m%d")

    def search(self, cql: str):
        return self.client.search(f"({cql}) and pd<={self._pd}")

    def filings_by_year(self, cql: str, years: list[int]):
        return self.client.filings_by_year(f"({cql}) and pd<={self._pd}", [y for y in years if y <= self.as_of.year])

    def forward_citations(self, publication_id: str):
        kept = []
        for c in self.client.forward_citations(publication_id):
            if c.date is not None and c.date <= self.as_of:
                kept.append(c)
            else:
                self.citations_left_out += 1
        return kept


def replay_streams(asset, profile_row, *, as_of: date, cut, pipeline_cfg, public_index=None, s2_client=None,
                   ted_client=None):
    """Run S1 public / S2 / S3 / S4 / S5 as of ``as_of``. Returns the stream results."""
    from .streams.retrieval import LexicalRetriever
    from .streams.s1_funding import S1FundingStream
    from .streams.s2_patents import S2PatentsStream
    from .streams.s3_roadmaps import S3RoadmapsStream, corpus_text, load_corpus
    from .streams.s4_taxonomy import S4TaxonomyStream

    profile = profile_view(profile_row)
    cut.ledger.append(_item("query_terms", f"asset_profile:{profile_row.id}",
                            "industry terms used to re-query the streams: " + ", ".join(profile.query_terms[:6]),
                            None, True,
                            f"declared exception: used only to form the queries, never as evidence — written by "
                            f"{profile_row.model} on {profile_row.created_at:%Y-%m-%d}, a contamination risk"))
    results = []
    streams = pipeline_cfg.streams

    # S4 — deterministic tags on the terms
    results.append(S4TaxonomyStream(pipeline_cfg.taxonomy).run(profile))
    cut.ledger.append(_item("taxonomy", "config/taxonomy.yaml", "EU taxonomy tags", None, True,
                            "deterministic on the terms — today's taxonomy, not dated"))

    # S3 — dated corpus documents only
    section = streams.section("s3_roadmaps")
    docs = load_corpus(section["corpus_path"])
    s3 = S3RoadmapsStream(LexicalRetriever(docs, corpus_text), config=section)
    would = {h.doc.id: h.doc for h in s3.retriever.query(s3._query_text(profile), top_k=s3.top_k)
             if h.score >= s3.min_score}
    admitted = []
    for d in docs:
        ok = d.published and _iso(d.published) and date.fromisoformat(_iso(d.published)) <= as_of
        if ok:
            admitted.append(d)
        if d.id in would:  # only documents that matter for this asset go to the ledger
            cut.admit("roadmap", f"s3:{d.id}", f"{d.doc_type}: {d.title}", d.published,
                      reason_ok="published on or before the cut-off",
                      undated="no publication date in the corpus — left out")
    if admitted:
        results.append(S3RoadmapsStream(LexicalRetriever(admitted, corpus_text), config=section).run(profile))

    # S1 — EU public funding, projects started by the date (no mock, no licensed private capital)
    s1_cfg = streams.section("s1_funding")
    if public_index is not None:
        dated = DatedPublicIndex(public_index, as_of)
        res = S1FundingStream(None, config=s1_cfg, public_index=dated).run(profile, as_of_year=as_of.year)
        for e in res.evidence():
            cut.admit("eu_project", e.source.locator, e.snippet[:90], _start_of(e.snippet),
                      reason_ok="project started on or before the cut-off")
        if dated.left_out_later:
            cut.exclude("eu_project", "cordis:later", f"{dated.left_out_later} matching project(s) started after "
                        "the cut-off", "started after the cut-off")
        results.append(res)
    else:
        cut.exclude("eu_project", "cordis", "EU public funding (CORDIS)", "corpus not loaded — not replayed")
    cut.exclude("private_funding", "s1_funding", "private funding rounds",
                "not replayable by date (no licensed feed; demo figures are synthetic)")

    # S2 — EPO OPS, only with a client
    if s2_client is not None:
        dated2 = DatedS2Client(s2_client, as_of)
        from .pipeline import _publication_id

        res = S2PatentsStream(dated2, config=streams.section("s2_patents")).run(
            profile, publication_id=_publication_id(asset), as_of_year=as_of.year,
            class_codes=getattr(asset, "classification_codes", None))
        cut.ledger.append(_item("patents", "epo_ops", "neighbouring patents, filing trend, forward citations",
                                as_of, True, f"queried with pd<={as_of.isoformat()}; "
                                f"{dated2.citations_left_out} later or undated citation(s) left out"))
        results.append(res)
    else:
        cut.exclude("patents", "epo_ops", "patents and citations (EPO OPS)", "no EPO OPS key — not replayed")

    # S5 — TED public tenders, window ending at the cut-off, each notice by publication date
    if ted_client is not None:
        from .streams.s5_procurement import S5ProcurementStream

        s5 = S5ProcurementStream(ted_client, config=streams.sections.get("s5_procurement") or {})
        res = s5.run(profile, as_of=as_of)
        if res is None:
            cut.exclude("public_tender", "ted", "public procurement notices (TED)",
                        f"not measurable — {s5.last_note}")
        else:
            for e in res.signal("public_procurement_notices").evidence:
                cut.admit("public_tender", e.source.locator, e.snippet[:90], e.observed_at,
                          reason_ok="published on TED on or before the cut-off")
            results.append(res)
    else:
        cut.exclude("public_tender", "ted", "public procurement notices (TED)", "TED switched off — not replayed")
    return results


def _start_of(snippet: str):
    import re

    m = re.search(r"\bstart (\d{4}-\d{2}-\d{2})\b", snippet or "")
    return m.group(1) if m else None


def _item(kind, ref, label, when, included, reason):
    from .evaluation import LedgerItem, _as_date

    d = _as_date(when)
    return LedgerItem(kind, ref, label, d.isoformat() if d else None, included, reason)


def replay_score(asset_view, results, scoring_cfg) -> tuple[list[dict], list]:
    """Score dimensions and evidence rows from replayed results (for the diagnosis and priority)."""
    from .scoring import ScoringInputs, score_ventureability

    score = score_ventureability(ScoringInputs(asset_view, results), scoring_cfg)
    dims = [{"dimension": d.dimension, "value": d.value, "rationale": d.rationale} for d in score.dimensions]
    rows = [SimpleNamespace(stream=e.stream, snippet=e.snippet, link=e.link) for r in results for e in r.evidence()]
    return dims, rows


def replay_sources(config_dir: str = "config") -> dict:
    """What the date-filtered re-query can use here: configs, the CORDIS index if loaded, EPO OPS if keyed,
    TED unless switched off."""
    import os

    from .pipeline import PipelineConfig
    from .streams.s1_public import load_index

    cfg = PipelineConfig.from_files(config_dir=config_dir)
    public = (cfg.streams.section("s1_funding").get("public") or {})
    client = None
    if os.environ.get("FORGE_EPO_OPS_KEY"):
        try:
            from .config import load_connectors_config
            from .connectors.epo_ops import OpsClient, OpsSettings
            from .streams.s2_patents import OpsS2Client

            client = OpsS2Client(OpsClient(OpsSettings.from_config(
                load_connectors_config(f"{config_dir}/connectors.yaml"))))
        except Exception:  # noqa: BLE001 - EPO is optional
            client = None
    from .seed import build_ted_client

    return {"pipeline_cfg": cfg, "public_index": load_index(public.get("corpus_path")), "s2_client": client,
            "ted_client": build_ted_client(config_dir)}
