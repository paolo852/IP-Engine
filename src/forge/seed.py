"""Offline demo seeding — synthetic public assets, no credentials, no network.

This populates a database with a handful of SYNTHETIC patents (rule 4: invented,
public-style data only) and runs the pipeline against them using an *offline*
profiling provider, so the web demo has grounded, scored, corroborated assets to
show without an LLM key or any external API.

The offline provider is deliberately honest: it grounds every profile statement
in a verbatim span of the asset's own text (the same grounding contract the real
LLM must satisfy), so nothing fabricated reaches the store. Patents-only here, as
those carry a dormancy ruleset; S2/S1 (patents/funding) need live credentials and
are simply absent — the score reports its reduced coverage rather than inventing.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db.models import Asset, AssetType, FieldProvenance, Licence, Source
from .llm.provider import LLMResponse
from .pipeline import Pipeline, PipelineConfig
from .repository import (
    AssetBundle,
    ProvenanceEntry,
    get_asset,
    get_score,
    save_asset,
)

# -- offline profiling provider --------------------------------------------
_STOPWORDS = {
    "a", "an", "and", "the", "of", "for", "to", "in", "on", "with", "by", "from",
    "per", "into", "at", "as", "is", "are", "that", "this", "it", "its", "not",
    "synthetic", "invented", "real", "patent", "comprising", "method", "system",
}


def _parse_source_blob(user: str) -> dict[str, str]:
    """Recover {field -> text} from the profiling prompt's SOURCE block."""
    body = user.split("<<<", 1)[-1].rsplit(">>>", 1)[0]
    fields: dict[str, list[str]] = {}
    current: str | None = None
    for line in body.splitlines():
        marker = re.match(r"\[(\w+)\]\s*$", line.strip())
        if marker:
            current = marker.group(1)
            fields[current] = []
        elif current is not None:
            fields[current].append(line)
    return {name: "\n".join(lines).strip() for name, lines in fields.items()}


def _sentences(text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"(?<=[.;])\s+", text) if p.strip()]
    return parts or ([text.strip()] if text.strip() else [])


def _keywords(text: str, limit: int = 4) -> list[str]:
    seen: list[str] = []
    for raw in re.findall(r"[A-Za-z][A-Za-z\-]{3,}", text.lower()):
        if raw in _STOPWORDS or raw in seen:
            continue
        seen.append(raw)
        if len(seen) >= limit:
            break
    return seen


class OfflineProfilingProvider:
    """An ``LLMProvider`` that profiles from verbatim spans — no network, no LLM.

    It reads the SOURCE block, takes exact substrings for problem/solution/
    application quotes (so grounding verification passes), and derives query terms
    from keywords. Output matches the profiling JSON schema.
    """

    model = "offline-profiler-v1"
    curated_model = "offline-demo-curated-v1"

    def __init__(self, curated: dict | None = None) -> None:
        # title -> {"technology_summary": str, "applications": [...]}: hand-written
        # demo markets standing in for what the LLM would produce (labelled as such
        # in the UI). Quotes stay verbatim spans of the asset, so grounding holds.
        self.curated = curated or {}

    def complete(self, system, user, *, json_schema=None, max_tokens=None) -> LLMResponse:
        fields = _parse_source_blob(user)
        abstract = fields.get("abstract", "")
        claims = fields.get("claims_or_description", "")
        title = fields.get("title", "")

        abstract_sents = _sentences(abstract)
        claims_sents = _sentences(claims)

        problem_quote = abstract_sents[0] if abstract_sents else (title or claims)
        solution_quote = (
            claims_sents[0]
            if claims_sents
            else (abstract_sents[-1] if abstract_sents else title)
        )
        app_quote = title or problem_quote

        terms = _keywords(f"{title} {abstract}")
        curated = self.curated.get(title)
        if curated:
            payload = {
                "technology_summary": curated["technology_summary"],
                "problem": {"value": problem_quote, "quote": problem_quote},
                "solution": {"value": solution_quote, "quote": solution_quote},
                "applications": [dict(app, quote=title) for app in curated["applications"]],
                "query_terms": terms,
            }
            return LLMResponse(text=json.dumps(payload), model=self.curated_model)
        payload = {
            "technology_summary": title,
            "problem": {"value": problem_quote, "quote": problem_quote},
            "solution": {"value": solution_quote, "quote": solution_quote},
            # Offline can't invent markets, so the single application reuses the
            # asset's own terms as industry_terms (degraded placeholder, honest).
            "applications": [
                {"value": app_quote, "quote": app_quote, "industry_terms": terms}
            ],
            "query_terms": terms,
        }
        return LLMResponse(text=json.dumps(payload), model=self.model)


# -- synthetic demo assets (rule 4: invented, public-style) -----------------
@dataclass
class _Spec:
    locator: str
    title: str
    abstract: str
    claims: str
    inventors: list[str]
    owners: list[str]
    legal_status: str
    key_dates: dict
    fee_status: str
    classification_codes: list | None = None
    co_owners: list | None = None


_DEMO_SPECS: list[_Spec] = [
    _Spec(
        locator="synthetic://demo/patent/EP-FAKE-1001",
        title="Low-power photonic interconnect for edge AI accelerators",
        abstract=(
            "A photonic interconnect architecture reduces inter-chip energy per bit "
            "for edge inference workloads. The design targets dense accelerator racks "
            "where electrical links dominate the power budget."
        ),
        claims=(
            "An interconnect comprising a micro-ring modulator array coupled to a "
            "silicon waveguide and a wavelength-division multiplexing controller. "
            "The controller balances optical channels to hold bit-error rate within a "
            "fixed bound."
        ),
        inventors=["A. Rossi", "B. Bianchi"],
        owners=["Synthetic Research Org"],
        legal_status="granted",
        key_dates={"priority_date": "2017-03-04", "filing_date": "2018-03-01",
                   "grant_date": "2021-06-21"},
        fee_status="lapsing",
        classification_codes=["G02B 6/12", "H04B 10/80"],
    ),
    _Spec(
        locator="synthetic://demo/patent/EP-FAKE-1002",
        title="Solid-state electrolyte for long-life grid storage batteries",
        abstract=(
            "A solid-state electrolyte improves cycle life in stationary grid storage "
            "batteries. The formulation suppresses dendrite growth at high current "
            "density."
        ),
        claims=(
            "A solid electrolyte composition comprising a sulfide glass matrix and a "
            "lithium-stabilising additive. The composition maintains ionic conductivity "
            "across a wide temperature range."
        ),
        inventors=["C. Verdi", "D. Neri"],
        owners=["Synthetic Energy Institute"],
        legal_status="granted",
        key_dates={"priority_date": "2016-09-10", "filing_date": "2017-09-01",
                   "grant_date": "2020-11-12"},
        fee_status="lapsed",
        classification_codes=["H01M 10/0562"],
    ),
    _Spec(
        locator="synthetic://demo/patent/EP-FAKE-1003",
        title="Soil-moisture sensing network for precision irrigation",
        abstract=(
            "A wireless soil-moisture sensing network schedules precision irrigation "
            "to cut water use in arid farmland. Nodes self-calibrate against local "
            "soil composition."
        ),
        claims=(
            "A sensing network comprising buried capacitive probes and a gateway that "
            "computes an irrigation schedule from a moisture gradient. The gateway "
            "defers watering when rainfall is forecast."
        ),
        inventors=["E. Galli"],
        owners=["Synthetic Agritech Lab"],
        legal_status="pending",
        key_dates={"priority_date": "2021-05-20", "filing_date": "2022-05-18"},
        fee_status="active",
        classification_codes=["A01G 25/16"],
    ),
    _Spec(
        locator="synthetic://demo/patent/EP-FAKE-1004",
        title="Enzymatic process for depolymerising mixed plastic waste",
        abstract=(
            "An enzymatic process depolymerises mixed plastic waste into reusable "
            "monomers at moderate temperature. The process tolerates contaminated "
            "feedstock without pre-sorting."
        ),
        claims=(
            "A process comprising contacting shredded polymer with an engineered "
            "hydrolase under controlled pH. The monomer stream is recovered by "
            "membrane separation."
        ),
        inventors=["F. Costa", "G. Marino"],
        owners=["Synthetic Materials Consortium"],
        legal_status="granted",
        key_dates={"priority_date": "2015-01-15", "filing_date": "2016-01-12",
                   "grant_date": "2019-04-09"},
        fee_status="lapsing",
        classification_codes=["C08J 11/10"],
        co_owners=["Synthetic University"],
    ),
]


# Hand-written candidate markets for the demo assets — what the LLM application
# decomposition would produce. Shown in the UI as a curated synthetic stand-in.
_DEMO_MARKETS: dict = {
    "Low-power photonic interconnect for edge AI accelerators": {
        "technology_summary": "Micro-ring modulator photonic interconnect",
        "applications": [{
            "value": "Energy-efficient data centre interconnect",
            "end_customer": "hyperscale data centre operators",
            "use_case": "cutting rack power in AI clusters",
            "industry_terms": ["co-packaged optics", "optical transceivers", "silicon photonics"],
        }],
    },
    "Solid-state electrolyte for long-life grid storage batteries": {
        "technology_summary": "Sulfide solid-state electrolyte",
        "applications": [{
            "value": "Long-duration grid energy storage",
            "end_customer": "electricity grid operators and utilities",
            "use_case": "balancing renewable generation",
            "industry_terms": ["battery cell manufacturing", "solid-state batteries", "electrolyte materials"],
        }],
    },
    "Soil-moisture sensing network for precision irrigation": {
        "technology_summary": "Capacitive soil-moisture probe network",
        "applications": [{
            "value": "Water-saving irrigation for arid farms",
            "end_customer": "farm cooperatives",
            "use_case": "scheduling irrigation to cut water consumption",
            "industry_terms": ["agritech sensors", "precision agriculture", "IoT sensing"],
        }],
    },
    "Enzymatic process for depolymerising mixed plastic waste": {
        "technology_summary": "Engineered hydrolase depolymerisation",
        "applications": [{
            "value": "Recycled monomers for food-grade packaging",
            "end_customer": "packaging converters",
            "use_case": "meeting recycled-content targets",
            "industry_terms": ["chemical recycling", "enzymatic recycling", "monomer recovery"],
        }],
    },
}

# A SYNTHETIC relationship graph (rule 6 / brief §9: invented companies and ties,
# never real contact data). source_ref is honest about being synthetic.
_DEMO_GRAPH: list[dict] = [
    {"name": "Lumen Optics GmbH", "country": "DE", "sector": "optical transceivers",
     "type": "collaborative_project", "layer": 0, "topic": "PHOTONET-SYN", "ref": "synthetic:project:DEMO-01"},
    {"name": "Nordic Hyperscale Data AB", "country": "SE", "sector": "hyperscale data centre",
     "type": "research_contract", "layer": 1, "topic": "RACKPOWER-SYN", "ref": "synthetic:contract:DEMO-02"},
    {"name": "Voltara Cells S.p.A.", "country": "IT", "sector": "battery cell manufacturing",
     "type": "collaborative_project", "layer": 0, "topic": "GRIDSTORE-SYN", "ref": "synthetic:project:DEMO-03"},
    {"name": "Alpine Grid Utilities AG", "country": "AT", "sector": "electricity grid utilities",
     "type": "collaborative_project", "layer": 0, "topic": "GRIDSTORE-SYN", "ref": "synthetic:project:DEMO-03"},
    {"name": "AgriSense Devices Ltd", "country": "IE", "sector": "agritech sensors",
     "type": "industrial_phd", "layer": 1, "topic": "SOILNET-SYN", "ref": "synthetic:contract:DEMO-04"},
    {"name": "Po Valley Farm Cooperative", "country": "IT", "sector": "farm cooperatives",
     "type": "other", "layer": 2, "topic": "researcher knows the cooperative", "ref": None},
    {"name": "EcoMonomer Chemicals BV", "country": "NL", "sector": "chemical recycling",
     "type": "collaborative_project", "layer": 0, "topic": "ENZYCYCLE-SYN", "ref": "synthetic:project:DEMO-05"},
    {"name": "PackRight Packaging SA", "country": "FR", "sector": "packaging converters",
     "type": "collaborative_project", "layer": 0, "topic": "ENZYCYCLE-SYN", "ref": "synthetic:project:DEMO-05"},
]

# Synthetic human validations, chosen so the demo shows every routing state:
# venture (customer + high TRL), option (producer + low TRL), park (denied/no
# response), and pending (nothing recorded yet).
_DEMO_VALIDATIONS: dict = {
    "Low-power photonic interconnect for edge AI accelerators": {
        "trl": "6-9",
        "needs": [("Nordic Hyperscale Data AB", "customer", "need_confirmed")],
    },
    "Solid-state electrolyte for long-life grid storage batteries": {
        "trl": "2-4",
        "needs": [("Voltara Cells S.p.A.", "producer", "need_confirmed")],
    },
    "Enzymatic process for depolymerising mixed plastic waste": {
        "trl": "6-9",
        "needs": [("PackRight Packaging SA", "customer", "need_denied"),
                  ("EcoMonomer Chemicals BV", "producer", "no_response")],
    },
}


def synthetic_demo_bundles() -> list[AssetBundle]:
    """Build the synthetic demo assets, each fully grounded (rule 1)."""
    bundles: list[AssetBundle] = []
    for spec in _DEMO_SPECS:
        src = Source(
            source_type="synthetic",
            licence=Licence.synthetic,
            locator=spec.locator,
            retrieved_at=datetime(2026, 1, 15, tzinfo=timezone.utc),
        )
        asset = Asset(
            asset_type=AssetType.patent,
            source_layer="L1.synthetic",
            title=spec.title,
            abstract=spec.abstract,
            claims_or_description=spec.claims,
            inventors=spec.inventors,
            owners=spec.owners,
            legal_status=spec.legal_status,
            key_dates=spec.key_dates,
            fee_status=spec.fee_status,
            encumbrances="none recorded",
            classification_codes=spec.classification_codes,
            co_owners=spec.co_owners,
        )
        fields = asset.populated_groundable_fields()
        provenance = [
            ProvenanceEntry(field_name=f, source=src, note="synthetic demo")
            for f in fields
        ]
        bundles.append(AssetBundle(asset=asset, provenance=provenance))
    return bundles


def build_stream_clients(config_dir: str = "config"):
    """Build the optional cross-referencing stream clients from the environment.

    S3 (roadmaps) and S4 (taxonomy) always run offline and need nothing here. S2
    (EPO OPS patents) is a free source that needs an OAuth2 key; S1 (Dealroom
    funding) is licensed. Each activates only when its credential is present;
    absent or failing clients are skipped so one source never blocks the rest
    (rule 7). Returns ``(s2_client, s1_client)``, either of which may be None.
    """
    s2_client = s1_client = None
    if os.environ.get("FORGE_EPO_OPS_KEY"):
        try:
            from .config import load_connectors_config
            from .connectors.epo_ops import OpsClient, OpsSettings
            from .streams.s2_patents import OpsS2Client

            settings = OpsSettings.from_config(
                load_connectors_config(f"{config_dir}/connectors.yaml")
            )
            s2_client = OpsS2Client(OpsClient(settings))
        except Exception:  # noqa: BLE001 - S2 is optional; never block scoring
            s2_client = None
    if os.environ.get("FORGE_DEALROOM_API_KEY"):
        try:
            from .config import load_streams_config
            from .connectors.http import UrllibTransport
            from .streams.s1_funding import DealroomS1Client

            base_url = load_streams_config(f"{config_dir}/streams.yaml").section(
                "s1_funding"
            )["base_url"]
            s1_client = DealroomS1Client(UrllibTransport(), base_url=base_url)
        except Exception:  # noqa: BLE001 - S1 is optional/licensed
            s1_client = None
    else:
        # No Dealroom licence -> run S1 on the synthetic mock by default (E5), so
        # the funding stream contributes a (clearly synthetic) signal out of the box.
        from .streams.s1_funding import MockS1Client

        s1_client = MockS1Client()
    return s2_client, s1_client


@dataclass
class SeedReport:
    created: int
    skipped: int
    scored: int
    errors: list[str]

    def summary(self) -> str:
        return (
            f"seed: {self.created} created, {self.skipped} already present, "
            f"{self.scored} scored, {len(self.errors)} errors"
        )


def seed_demo(
    session: Session,
    *,
    policy=None,
    as_of: date | None = None,
    run_pipeline: bool = True,
) -> SeedReport:
    """Insert the synthetic demo assets and (optionally) run the offline pipeline.

    Idempotent: an asset whose synthetic locator is already stored is skipped.
    Returns a report so the CLI can print what happened.
    """
    created = skipped = scored = 0
    errors: list[str] = []

    existing = {
        s.locator
        for s in session.query(Source).filter(Source.source_type == "synthetic")
    }
    new_ids = []
    for bundle in synthetic_demo_bundles():
        locator = bundle.provenance[0].source.locator
        if locator in existing:
            skipped += 1
            continue
        try:
            asset = save_asset(session, bundle, policy=policy)
            created += 1
            new_ids.append(asset.id)
        except Exception as exc:  # noqa: BLE001 - report, don't abort the batch
            session.rollback()
            errors.append(f"{locator}: {exc}")

    # Self-healing: score the assets just created PLUS any demo asset left
    # unscored by an earlier partial run (e.g. a deploy that created rows but
    # crashed before scoring). Idempotent — already-scored assets are skipped.
    to_score = list(new_ids)
    demo_locators = [b.provenance[0].source.locator for b in synthetic_demo_bundles()]
    existing_demo_ids = session.execute(
        select(FieldProvenance.asset_id)
        .join(Source, FieldProvenance.source_id == Source.id)
        .where(Source.locator.in_(demo_locators))
        .distinct()
    ).scalars()
    for aid in existing_demo_ids:
        if aid not in to_score and get_score(session, aid) is None:
            to_score.append(aid)

    if run_pipeline and to_score:
        config = PipelineConfig.from_files(as_of=as_of)
        s2_client, s1_client = build_stream_clients()
        pipe = Pipeline(
            config,
            OfflineProfilingProvider(curated=_DEMO_MARKETS),
            s2_client=s2_client,
            s1_client=s1_client,
        )
        report = pipe.run(session, to_score)
        for r in report.results:
            if r.score is not None:
                scored += 1
            errors.extend(f"{r.asset_id}: {e}" for e in r.errors)

    try:
        _seed_need_matching(session)
    except Exception as exc:  # noqa: BLE001 - the demo still works without it
        session.rollback()
        errors.append(f"need-matching demo: {exc}")

    return SeedReport(created=created, skipped=skipped, scored=scored, errors=errors)


def _demo_assets(session: Session) -> dict:
    """Demo assets present in the store, keyed by title."""
    demo_locators = [b.provenance[0].source.locator for b in synthetic_demo_bundles()]
    ids = session.execute(
        select(FieldProvenance.asset_id)
        .join(Source, FieldProvenance.source_id == Source.id)
        .where(Source.locator.in_(demo_locators))
        .distinct()
    ).scalars()
    out = {}
    for aid in ids:
        asset = get_asset(session, aid)
        if asset is not None:
            out[asset.title] = asset
    return out


def _seed_need_matching(session: Session) -> None:
    """Populate the rest of the chain on the demo assets (idempotent): synthetic
    graph -> need hypotheses -> sample validations + inventor TRL -> a frozen
    diagnosis baseline. Each step is skipped where it already exists."""
    from .config import load_diagnosis_config, load_dormancy_config, load_needs_config, load_trl_config
    from .db.models import (
        DiagnosisSnapshot,
        InventorTrlCheck,
        NeedOutcome,
        NeedValidation,
        RelationshipType,
        Track,
    )
    from .diagnosis_validation import snapshot_diagnosis
    from .graph import add_relationship, resolve_company
    from .matching import get_need_hypotheses, run_matching
    from .validation import record_need_validation, record_trl_check

    companies = {}
    for row in _DEMO_GRAPH:
        company, _ = resolve_company(
            session, name=row["name"], country=row["country"], sector=row["sector"]
        )
        add_relationship(
            session, company, type=RelationshipType[row["type"]], source_layer=row["layer"],
            topic=row["topic"], source_ref=row["ref"],
        )
        companies[row["name"]] = company
    session.commit()

    assets = _demo_assets(session)
    needs_cfg = load_needs_config("config/needs.yaml")
    for asset in assets.values():
        if not get_need_hypotheses(session, asset.id):
            run_matching(session, asset, cfg=needs_cfg)

    for title, spec in _DEMO_VALIDATIONS.items():
        asset = assets.get(title)
        if asset is None:
            continue
        has_trl = session.query(InventorTrlCheck).filter_by(asset_id=asset.id).first()
        if not has_trl:
            record_trl_check(session, asset, trl_band=spec["trl"], recorded_by="demo inventor",
                             evidence={"prototype": spec["trl"] == "6-9"})
        for name, track, outcome in spec["needs"]:
            company = companies[name]
            exists = session.query(NeedValidation).filter_by(
                asset_id=asset.id, company_id=company.id, track=Track[track]
            ).first()
            if not exists:
                record_need_validation(
                    session, asset, company_id=company.id, track=Track[track],
                    outcome=NeedOutcome[outcome], validated_by="demo analyst",
                    note="synthetic demo validation",
                )

    cfgs = dict(
        cfg=load_diagnosis_config("config/diagnosis.yaml"),
        trl_cfg=load_trl_config("config/trl.yaml"),
        dormancy_cfg=load_dormancy_config("config/dormancy.yaml"),
    )
    for asset in assets.values():
        if not session.query(DiagnosisSnapshot).filter_by(asset_id=asset.id).first():
            snapshot_diagnosis(session, asset, trigger="manual", **cfgs)


def reset_demo(session: Session) -> int:
    """Delete the synthetic demo assets (and everything derived from them) plus the
    synthetic demo graph, so `forge seed` can rebuild the current demo cleanly."""
    from .db.models import Company
    from .repository import delete_asset

    removed = 0
    for asset in _demo_assets(session).values():
        removed += int(delete_asset(session, asset.id))
    names = [row["name"] for row in _DEMO_GRAPH]
    for company in session.query(Company).filter(Company.name.in_(names)):
        session.delete(company)
    session.commit()
    return removed
