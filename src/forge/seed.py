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
    asset_type: str = "patent"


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
    _Spec(
        locator="synthetic://demo/patent/EP-FAKE-1005",
        title="Printed hydrogen leak sensor for electrolyser stacks",
        abstract=(
            "A printed palladium-alloy sensor detects hydrogen leaks at ppm level in "
            "electrolyser stacks. The sensor runs unpowered between readings."
        ),
        claims=(
            "A leak sensor comprising a printed palladium-alloy film on a flexible "
            "substrate and a passive readout. The film resistance changes with hydrogen "
            "partial pressure."
        ),
        inventors=["H. Ferrari"],
        owners=["Synthetic Energy Institute"],
        legal_status="granted",
        key_dates={"priority_date": "2018-10-02", "filing_date": "2019-09-30",
                   "grant_date": "2022-03-15"},
        fee_status="paid",
        classification_codes=["G01N 27/12"],
    ),
    # New IP on the light track (Excellence §1.2.5) — not dormant stock.
    _Spec(
        locator="synthetic://demo/thesis/PHD-FAKE-2001",
        title="Self-healing polymer coating against leading-edge erosion of wind blades",
        abstract=(
            "A doctoral result: a microcapsule polymer coating that seals rain-erosion "
            "pits on wind turbine blades at ambient temperature, extending the interval "
            "between leading-edge repairs."
        ),
        claims=(
            "A coating comprising a polyurethane matrix and healing-agent microcapsules "
            "that rupture under impact. Field-like rain-erosion rig tests show pits sealing "
            "within 48 hours."
        ),
        inventors=["M. Romano (PhD candidate)", "P. Gallo (supervisor)"],
        owners=["Synthetic University"],
        legal_status="unpublished thesis",
        key_dates={"defence_date": "2027-04-15"},
        fee_status="n/a",
        asset_type="thesis",
    ),
    _Spec(
        locator="synthetic://demo/project/PRJ-FAKE-3001",
        title="Digital twin for predictive maintenance of water distribution networks",
        abstract=(
            "A project result: a hydraulic digital twin that predicts pipe bursts and "
            "leakage in water distribution networks from pressure and flow sensors, so "
            "utilities can plan maintenance before failures."
        ),
        claims=(
            "A software model calibrated on live pressure and flow data that ranks pipe "
            "segments by burst risk. Validated on a synthetic network of 400 km."
        ),
        inventors=["N. Greco", "S. Fontana"],
        owners=["Synthetic University", "Synthetic Water Consortium"],
        legal_status="project result",
        key_dates={"project_start": "2023-07-01", "project_end": "2027-06-30"},
        fee_status="n/a",
        asset_type="project_result",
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
    "Self-healing polymer coating against leading-edge erosion of wind blades": {
        "technology_summary": "Microcapsule self-healing polyurethane coating",
        "applications": [{
            "value": "Fewer blade repairs for offshore wind operators",
            "end_customer": "offshore wind operators",
            "use_case": "cutting downtime from leading-edge erosion repairs",
            "industry_terms": ["wind turbine maintenance", "blade coatings", "offshore wind"],
        }],
    },
    "Digital twin for predictive maintenance of water distribution networks": {
        "technology_summary": "Hydraulic digital twin for burst prediction",
        "applications": [{
            "value": "Predictive maintenance for water networks",
            "end_customer": "water utilities",
            "use_case": "reducing leakage and pipe bursts",
            "industry_terms": ["water utilities", "leak detection", "asset management software"],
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
    {"name": "Aeolus Blade Services A/S", "country": "DK", "sector": "wind turbine maintenance",
     "type": "collaborative_project", "layer": 0, "topic": "BLADECARE-SYN", "ref": "synthetic:project:DEMO-06"},
    {"name": "Aqualis Water Utilities S.p.A.", "country": "IT", "sector": "water utilities",
     "type": "research_contract", "layer": 1, "topic": "AQUATWIN-SYN", "ref": "synthetic:contract:DEMO-07"},
]

# Where each demo asset sits in the five-step flow, so every screen of the method
# is visible (all records synthetic). Fit records follow Excellence §1.2.3.
_FIT = dict(
    interviewee_role="Head of operations",
    decision_maker="CTO",
    company_confirmed=True,
)
_DEMO_FLOW: dict = {
    # Step 1 — waiting for the TTO
    "Printed hydrogen leak sensor for electrolyser stacks": {"stage": "screen"},
    # Step 2 — screened by the TTO, adopter lists ready
    "Soil-moisture sensing network for precision irrigation": {
        "stage": "map_adopters", "know_how": "E. Galli (inventor)", "reason": "no_validated_demand"},
    # Step 3 — interviews under way, fit gate not passed yet
    "Enzymatic process for depolymerising mixed plastic waste": {
        "stage": "validate", "know_how": "F. Costa (inventor)", "reason": "fragmented_ownership",
        "fits": [
            ("PackRight Packaging SA", "customer", "need_denied", dict(
                problem="recycled-content targets for food-grade trays",
                current_alternative="mechanically recycled PET flakes",
                consequence="fines from 2030 if targets are missed",
                performance_required="food-contact approval for the monomer stream",
                why_asset_fits="enzymatic route tolerates mixed feedstock",
                technical_gaps="food-contact approval not available")),
            ("EcoMonomer Chemicals BV", "producer", "no_response", {}),
        ],
        # nothing has moved for five weeks: the demo's "stuck" asset (config/worklist.yaml)
        "idle_days": 35},
    # Step 4 — fit gate passed, waiting for the committee
    "Solid-state electrolyte for long-life grid storage batteries": {
        "stage": "decide", "know_how": "C. Verdi (inventor)", "reason": "low_maturity", "trl": "2-4",
        "fits": [
            ("Voltara Cells S.p.A.", "producer", "need_confirmed", dict(
                problem="cycle life of stationary cells limits warranty terms",
                current_alternative="liquid-electrolyte LFP cells",
                consequence="10-year warranties priced as a risk premium",
                performance_required="5,000 cycles at 1C with <20% fade",
                why_asset_fits="sulfide electrolyte suppresses dendrites at high current",
                technical_gaps="cycle life at 2C not yet demonstrated",
                can_license=True)),
        ]},
    # Step 5 — a Venture Sprint is running
    "Low-power photonic interconnect for edge AI accelerators": {
        "stage": "execute", "know_how": "A. Rossi (inventor)", "reason": "no_validated_demand", "trl": "6-9",
        "fits": [
            ("Nordic Hyperscale Data AB", "customer", "need_confirmed", dict(
                problem="rack power is the binding constraint for AI clusters",
                current_alternative="electrical links and pluggable optics",
                consequence="clusters capped below planned density",
                performance_required="<1 pJ/bit at 400G per lane",
                why_asset_fits="micro-ring modulators cut link energy",
                technical_gaps="none")),
        ],
        "committee": ("venture_sprint", "L. Ferri (Day One operator)", 20)},
    # New IP — day-zero briefs (light track)
    "Self-healing polymer coating against leading-edge erosion of wind blades": {
        "stage": "brief", "trigger": "doctoral", "deadline": "2027-04-15"},
    "Digital twin for predictive maintenance of water distribution networks": {
        "stage": "brief", "trigger": "project_end", "deadline": "2027-06-30",
        "owner": "N. Greco", "next_step": "Pilot proposal to Aqualis before the consortium closes"},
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
            asset_type=AssetType(spec.asset_type),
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


def build_ted_client(config_dir: str = "config"):
    """S5 TED client (free, no key) unless switched off by config or FORGE_TED=0."""
    if os.environ.get("FORGE_TED", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    try:
        from .config import load_streams_config
        from .connectors.http import UrllibTransport
        from .streams.s5_procurement import DEFAULT_BASE_URL, LiveTedClient

        section = load_streams_config(f"{config_dir}/streams.yaml").sections.get("s5_procurement") or {}
        if not section.get("enabled", False):
            return None
        return LiveTedClient(UrllibTransport(), base_url=section.get("base_url") or DEFAULT_BASE_URL,
                             timeout=float(section.get("timeout_seconds", 30)))
    except Exception:  # noqa: BLE001 - S5 is optional; never block scoring
        return None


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

    try:
        _seed_screening(session)
    except Exception as exc:  # noqa: BLE001 - the demo still works without it
        session.rollback()
        errors.append(f"EU results demo: {exc}")
    try:
        _seed_ip_check(session)
    except Exception as exc:  # noqa: BLE001 - the demo still works without it
        session.rollback()
        errors.append(f"IP check demo: {exc}")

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

    _seed_flow(session, assets, companies)
    _seed_workspace(session, assets, companies)

    cfgs = dict(
        cfg=load_diagnosis_config("config/diagnosis.yaml"),
        trl_cfg=load_trl_config("config/trl.yaml"),
        dormancy_cfg=load_dormancy_config("config/dormancy.yaml"),
    )
    from .workflow import get_stage_row

    for asset in assets.values():
        row = get_stage_row(session, asset.id)
        if row is not None and row.track == "new_ip":
            continue  # new IP is not dormant stock: no dormancy diagnosis baseline
        if not session.query(DiagnosisSnapshot).filter_by(asset_id=asset.id).first():
            snapshot_diagnosis(session, asset, trigger="manual", **cfgs)


def _seed_flow(session: Session, assets: dict, companies: dict) -> None:
    """Walk each demo asset through the real flow functions up to its stage
    (idempotent: an asset already in the flow is left alone)."""
    from datetime import timedelta

    from .config import load_trl_config
    from .db.models import AssetStage, NeedOutcome
    from .fit import record_fit
    from .sprints import load_sprints_config
    from .validation import record_trl_check
    from .workflow import (
        FLOW,
        advance,
        committee_decide,
        record_screening,
        set_owner,
        sprint_pass_gate,
        start_new_ip,
    )

    today = date.today()
    trl_cfg = load_trl_config("config/trl.yaml")
    for title, plan in _DEMO_FLOW.items():
        asset = assets.get(title)
        if asset is None or session.query(AssetStage).filter_by(asset_id=asset.id).first():
            continue
        if plan["stage"] == "brief":
            start_new_ip(session, asset, trigger=plan["trigger"], actor="demo T2M Unit",
                         deadline=date.fromisoformat(plan["deadline"]), owner=plan.get("owner"))
            if plan.get("next_step"):
                set_owner(session, asset, owner=plan.get("owner"), next_step=plan["next_step"])
            continue
        target = FLOW.index(plan["stage"])
        if target == 0:
            continue
        record_screening(session, asset, dormancy_status="stalled", rights_status="clear",
                         know_how_holder=plan["know_how"], inactivity_reason=plan["reason"],
                         reason_source="engine_confirmed", checked_by="demo TTO")
        if plan.get("trl"):
            record_trl_check(session, asset, trl_band=plan["trl"], recorded_by="demo inventor",
                             evidence={"prototype": plan["trl"] == "6-9"})
        advance(session, asset, actor="demo T2M Unit", note="shortlisted for wave 1")
        if target >= 2:
            advance(session, asset, actor="demo T2M Unit", note="adopter lists reviewed")
        for name, role, outcome, fields in plan.get("fits", []):
            record_fit(session, asset, company_id=companies[name].id, adopter_role=role,
                       outcome=NeedOutcome[outcome], validated_by="demo Fellow",
                       interview_date=today - timedelta(days=30),
                       **(dict(_FIT, **fields) if fields else {}))
        if target >= 3:
            advance(session, asset, actor="demo T2M Unit", note="fit gate passed")
        if target >= 4:
            path, lead, days_ago = plan["committee"]
            committee_decide(session, asset, path=path, decided_by="demo committee", trl_cfg=trl_cfg,
                             sprint_specs=load_sprints_config(), sprint_lead=lead,
                             rationale="customer-confirmed need, ready technology, no incumbent licensee",
                             today=today - timedelta(days=days_ago))
            sprint_pass_gate(session, asset, by=lead, note="value proposition substantiated")
        if plan.get("idle_days"):
            _backdate_movement(session, asset.id, days=plan["idle_days"])


def _backdate_movement(session: Session, asset_id, *, days: int) -> None:
    """Shift an asset's recorded movement back in time (demo only), keeping its order."""
    from datetime import timedelta

    from .db.models import AssetStage, InventorTrlCheck, NeedValidation, ScreeningCheck, StageEvent

    shift = timedelta(days=days)
    for model, col in ((StageEvent, "at"), (ScreeningCheck, "checked_at"), (NeedValidation, "recorded_at"),
                       (InventorTrlCheck, "recorded_at"), (AssetStage, "updated_at")):
        for row in session.query(model).filter_by(asset_id=asset_id):
            if getattr(row, col) is not None:
                setattr(row, col, getattr(row, col) - shift)
    session.commit()


def _seed_workspace(session: Session, assets: dict, companies: dict) -> None:
    """Matching Workspace demo (idempotent): Needs from interviews, a partner channel
    and AI drafts; Capabilities from pipeline assets, a research line and a
    SYNTHETIC confidential disclosure; Matches in several states."""
    from .db.models import WsNeed
    from .workspace import (
        add_note,
        capability_from_asset,
        create_capability,
        create_need,
        draft_needs_from_roadmaps,
        move_match,
        propose_match,
        validate_need,
    )

    if session.query(WsNeed).filter(WsNeed.entered_by.like("demo%")).first():
        return
    by = "demo T2M Fellow"

    def company(name):
        return companies[name].id if name in companies else None

    rack = create_need(session, title="Cut rack power in AI clusters",
                       problem="Rack power is our binding constraint: electrical links eat the energy budget "
                               "of dense AI accelerator racks.",
                       source="interview", entered_by=by, company_id=company("Nordic Hyperscale Data AB"),
                       company_name="Nordic Hyperscale Data AB", sector="hyperscale data centre")
    pfas = create_need(session, title="Remove PFAS from drinking water at plant scale",
                       problem="New limits on PFAS in drinking water: our activated-carbon filters saturate "
                               "too fast and treatment costs are rising.",
                       source="partner_channel", entered_by="demo partner (Aqualis)",
                       company_id=company("Aqualis Water Utilities S.p.A."),
                       company_name="Aqualis Water Utilities S.p.A.", sector="water utilities")
    validate_need(session, pfas, by=by)  # a partner submission is accepted in triage by a person
    # ...and one still waiting in triage
    create_need(session, title="Predict blade icing before it stops the turbine",
                problem="Ice on blades in cold sites forces precautionary shutdowns; our SCADA alarms come "
                        "too late.",
                source="partner_channel", entered_by="demo partner (Aeolus)",
                company_id=company("Aeolus Blade Services A/S"), company_name="Aeolus Blade Services A/S",
                sector="wind turbine maintenance")
    erosion = create_need(session, title="Repair leading-edge erosion without stopping the turbine",
                          problem="Leading-edge erosion of wind blades forces costly rope-access repairs and "
                                  "downtime on offshore wind farms.",
                          source="interview", entered_by=by, company_id=company("Aeolus Blade Services A/S"),
                          company_name="Aeolus Blade Services A/S", sector="wind turbine maintenance")
    create_need(session, title="Detect hydrogen leaks in electrolyser halls cheaply",
                problem="Every electrolyser stack needs leak detection; certified detectors are expensive "
                        "and powered.",
                source="interview", entered_by=by, company_name="(not yet named — trade-fair contact)",
                sector="green hydrogen")
    draft_needs_from_roadmaps(session, by="demo engine")

    photonic = assets.get("Low-power photonic interconnect for edge AI accelerators")
    thesis = assets.get("Self-healing polymer coating against leading-edge erosion of wind blades")
    cap_ph = capability_from_asset(session, photonic, opened_by="demo T2M Unit") if photonic else None
    cap_th = capability_from_asset(session, thesis, opened_by="demo T2M Unit") if thesis else None
    for title in ("Printed hydrogen leak sensor for electrolyser stacks",
                  "Digital twin for predictive maintenance of water distribution networks"):
        if assets.get(title):
            capability_from_asset(session, assets[title], opened_by="demo T2M Unit")
    create_capability(session, title="Membrane separation and water treatment lab",
                      description="Research line on membrane separation for water treatment and "
                                  "drinking water purification.",
                      kind="research_line", opened_by="demo Prof. Marino", group_name="Process Engineering",
                      owner="demo Prof. Marino", synthetic=True)
    disclosure = create_capability(
        session, title="Graphene-oxide membrane that captures PFAS (pre-disclosure)",
        description="Invention disclosure: a graphene-oxide membrane that adsorbs PFAS from drinking water "
                    "and regenerates in place. Not yet filed.",
        kind="disclosure", opened_by="demo Prof. Marino", group_name="Process Engineering",
        owner="demo Prof. Marino", synthetic=True)

    if cap_ph:
        m = propose_match(session, rack, cap_ph, proposed_by="engine")
        move_match(session, m, "in_dialogue", actor=by)
        add_note(session, m, actor=by, text="Call with Nordic: power cap of 40 kW per rack; target <1 pJ/bit.")
        move_match(session, m, "direction_decided", actor="demo committee",
                   text="Venture Sprint with Nordic as first design partner")
    m = propose_match(session, pfas, disclosure, proposed_by="engine")
    move_match(session, m, "in_dialogue", actor="demo TTO")
    add_note(session, m, actor="demo TTO", text="NDA signed before any technical detail was shared; "
                                                "filing decision pending.")
    if cap_th:
        propose_match(session, erosion, cap_th, proposed_by="engine")


def reset_demo(session: Session) -> int:
    """Delete the synthetic demo assets (and everything derived from them) plus the
    synthetic demo graph, so `forge seed` can rebuild the current demo cleanly."""
    from .db.models import Company
    from .repository import delete_asset

    from .db.models import WsCapability, WsNeed

    session.query(WsNeed).filter(WsNeed.entered_by.like("demo%")).delete(synchronize_session=False)
    session.query(WsCapability).filter(WsCapability.opened_by.like("demo%")).delete(synchronize_session=False)
    session.commit()
    removed = 0
    for asset in _demo_assets(session).values():
        removed += int(delete_asset(session, asset.id))
    names = [row["name"] for row in _DEMO_GRAPH]
    for company in session.query(Company).filter(Company.name.in_(names)):
        session.delete(company)
    session.commit()
    return removed


DEMO_RESET_MARKER = "demo_reset"


def reset_demo_once(session: Session, token: str) -> bool:
    """Reset the demo only if `token` differs from the last one applied (stored in the
    database), so a host that restarts the container (e.g. a free plan waking up) does
    not wipe the demo again on every start. Returns True when a reset ran."""
    from .db.models import AppMarker

    token = (token or "").strip()
    if not token or token.lower() in ("0", "false", "no", "off"):
        return False
    marker = session.get(AppMarker, DEMO_RESET_MARKER)
    if marker is not None and marker.value == token:
        return False
    reset_demo(session)
    marker = session.get(AppMarker, DEMO_RESET_MARKER)
    if marker is None:
        session.add(AppMarker(key=DEMO_RESET_MARKER, value=token[:200], set_at=datetime.now(timezone.utc)))
    else:
        marker.value = token[:200]
        marker.set_at = datetime.now(timezone.utc)
    session.commit()
    return True


_DEMO_SCREENING = [
    # invented projects: number, acronym, title, plan, outputs, partners (name, type, country, hospital), summary
    ("SYN-0001", "CARDIOWATCH", "Wearable patch for early detection of heart failure (synthetic)",
     "We will develop a wearable patch and a decision support algorithm that warns clinicians when a patient with heart failure "
     "is getting worse. A clinical study in two hospitals will test it.",
     [("Working prototype of the wearable patch with firmware", "Demonstrators, pilots, prototypes"),
      ("Trained algorithm for early warning, with documentation", "Demonstrators, pilots, prototypes")],
     [("Example University of Technology", "HES", "IT"), ("Example City Hospital", "PUB", "ES"), ("Example Devices Ltd", "PRC", "IE")],
     "The patch was built and used by 42 patients in a feasibility study at the partner hospital. A patent application was filed. "
     "The certification as a medical device has not started."),
    ("SYN-0002", "SEPSIQUICK", "Point-of-care diagnostic test for sepsis (synthetic)",
     "The project aims at a point-of-care diagnostic test that finds sepsis biomarkers in one hour.",
     [("Assay kit prototype for three biomarkers", "Demonstrators, pilots, prototypes")],
     [("Example Institute of Biomedicine", "REC", "DE"), ("Example Diagnostics GmbH", "PRC", "DE")], None),
    ("SYN-0003", "HOMEREHAB", "Integrated care pathway for stroke rehabilitation at home (synthetic)",
     "We will design an integrated care pathway for stroke patients and a mobile app for exercises at home.",
     [], [("Example University of Health Sciences", "HES", "PT")], None),
    ("SYN-0004", "PHOTOSENSE", "Printed optical sensor for process control in food plants (synthetic)",
     "The project will develop a low-cost optical sensor for food lines. The same sensor could monitor wounds in hospital patients.",
     [("Prototype of the printed optical sensor with readout electronics, tested in a real environment (TRL 6)",
       "Demonstrators, pilots, prototypes")],
     [("Example Photonics Institute", "REC", "NL"), ("Example Foods SpA", "PRC", "IT")], None),
]


_DEMO_CROSS = {"SYN-0004"}  # from another part of the programme: only on the results map


def _seed_screening(session: Session) -> None:
    """Invented projects in the EU results screening, only while no real load exists."""
    from datetime import timedelta

    from . import screening as sc
    from .db.models import ScreeningRecord

    if sc.last_load(session) or session.query(ScreeningRecord).first():
        return
    cfg = sc.load_screening_config()
    found = {}
    for i, (pid, acr, title, plan, outs, orgs, _s) in enumerate(_DEMO_SCREENING):
        found[pid] = {
            "project_id": pid, "programme": "HORIZON" if pid in _DEMO_CROSS else "H2020", "scope": "cross" if pid in _DEMO_CROSS else "health",
            "cluster": "he4" if pid in _DEMO_CROSS else "sc1", "acronym": acr, "title": title, "objective": plan,
            "topic": "SYNTHETIC-TOPIC", "topic_title": "Invented topic", "scheme": "RIA", "status": "CLOSED",
            "start_date": date.today() - timedelta(days=1900), "end_date": date.today() - timedelta(days=400 + 90 * i), "fields": [],
            "partners": [{"name": n, "type": t, "role": "participant" if k else "coordinator", "country": c, "nuts": "",
                          "hospital": sc.is_hospital(n, cfg)} for k, (n, t, c) in enumerate(orgs)],
            "outputs": [{"title": t, "type": ty, "url": "", "kind": "output"} for t, ty in outs]}
    sc.store(session, found, cfg, synthetic=True)
    for pid, *_rest, summary in _DEMO_SCREENING:
        rec = session.query(ScreeningRecord).filter_by(project_id=pid).one()
        rec.url = ""  # no CORDIS page exists for an invented project
        if pid == "SYN-0001":
            rec.listings = [{"platform": "euip", "id": "", "url": "", "published": (date.today() - timedelta(days=60)).isoformat(),
                             "radar": {"level": "Exploring", "date": ""}}]
        if summary:
            rec.summary, rec.summary_read_at = summary, datetime.now(timezone.utc)
        sc.refresh(rec, cfg)
    session.commit()


def _seed_ip_check(session: Session) -> None:
    """One invented IP check on the hydrogen-sensor asset (idempotent): a licence offer
    whose claim, know-how, third-party title and price each leave one question open."""
    from datetime import timedelta

    from . import ipcase as ip

    asset = _demo_assets(session).get("Printed hydrogen leak sensor for electrolyser stacks")
    if asset is None:
        return
    if ip.cases_for(session, asset.id):
        return _seed_ip_search(session, asset)
    today = date.today()
    by = "demo.pm"
    case = ip.create_case(session, asset, title="Licence offer for sensor V2 (synthetic)", question="acquire", by=by,
                          relevant_date=today + timedelta(days=60))
    v = ip.add_version(session, case, label="V2", by=by, source="Synthetic specification V2, drawing 4", description=(
        "The V2 sensor has a printed palladium-alloy film on a flexible substrate. A clamp band holds it on the pipe "
        "(drawing 4). It harvests energy from vibration. The alarm threshold changes with the load of the stack. "
        "The start-up circuit is supplied by a third party."))["version"]
    ip.confirm_version(session, case, v, by="demo.techlead")
    start = (today + timedelta(days=365)).isoformat()
    ip.set_activities(session, case, [
        {"country": "IT", "activity": "make", "by": "Synthetic Contract Maker", "third_party": True, "start": start},
        {"country": "IT", "activity": "sell", "start": start}, {"country": "DE", "activity": "sell", "start": start}], by=by)
    ip.save_right(session, case, by=by, kind="patent", name="Patent A", holder="Synthetic Energy Institute",
                  grantor="Synthetic Energy Institute", grant_document="Register extract (synthetic)",
                  terms={"exclusive": "yes", "field": "electrolyser monitoring", "territories": "IT, DE", "sublicence": "yes",
                         "improvements": "stay with whoever makes them", "termination": "6 months' notice",
                         "public_funding": "no"}, source="Licence draft (synthetic), p. 2")
    ip.save_right(session, case, by=by, kind="know_how", name="Calibration manual", holder="Synthetic Energy Institute",
                  contributors="a project partner (synthetic)", source="Manual (synthetic), signature page")
    own = ip.add_reference(session, case, by=by, purpose="own", kind="patent", number="EP-FAKE-1005",
                           title="Printed hydrogen leak sensor", source="Synthetic register",
                           text="1. A leak sensor comprising a printed palladium-alloy film on a flexible substrate and a magnetic "
                                "mount fixing the sensor to the pipe.")
    ip.add_element(session, case, own, by=by, text="printed palladium-alloy film", result="match",
                   ref_quote="a printed palladium-alloy film on a flexible substrate",
                   product_quote="a printed palladium-alloy film on a flexible substrate")
    ip.add_element(session, case, own, by=by, text="magnetic mount", result="difference",
                   ref_quote="a magnetic mount fixing the sensor to the pipe", product_quote="A clamp band holds it on the pipe")
    third = ip.add_reference(session, case, by=by, purpose="fto", kind="patent", number="EP-FAKE-B", title="Start-up circuit for "
                             "energy-harvesting sensors", source="Synthetic register",
                             text="1. A start-up circuit for a sensor powered by vibration, comprising a storage capacitor and a "
                                  "comparator that wakes the sensor.")
    ip.set_status(session, case, third, by=by, country="DE", status="in_force", source="Synthetic register", checked=today)
    ip.add_element(session, case, third, by=by, text="sensor powered by vibration", result="match",
                   ref_quote="a sensor powered by vibration", product_quote="It harvests energy from vibration")
    ip.add_element(session, case, third, by=by, text="capacitor and comparator that wakes the sensor", result="missing",
                   ref_quote="a storage capacitor and a comparator that wakes the sensor",
                   note="ask the supplier for the circuit diagram")
    d1 = ip.add_reference(session, case, by=by, purpose="prior_art", kind="article", title="D1: leak alarms with a fixed threshold "
                          "(synthetic)", published_on=today - timedelta(days=900), source="Synthetic library",
                          text="The printed film sensor triggers the alarm at a fixed threshold.")
    ip.add_element(session, case, d1, by=by, text="printed film sensor", result="match", ref_quote="The printed film sensor",
                   product_quote="a printed palladium-alloy film")
    ip.add_element(session, case, d1, by=by, text="threshold that follows the load", result="difference",
                   ref_quote="at a fixed threshold", product_quote="The alarm threshold changes with the load of the stack")
    ip.add_search(session, case, by=by, purpose="fto", source="Synthetic patent database", query="vibration-powered leak sensor",
                  run_on=today, countries=["IT", "DE"], results=42, exclusions="38 titles on optical sensors")
    ip.add_scenario(session, case, by=by, label="Licence, sales in Germany", assumptions="Invented planning figures",
                    inputs=ip.scenario_inputs({"first_year": 3, "last_year": 7, "cash_with": 100000, "cash_without": 0,
                                               "sales": 2000000, "probability_pct": 50, "rate_pct": 10, "integration": 60000,
                                               "upfront": 80000}))
    session.commit()
    _seed_ip_search(session, asset)


def _seed_ip_search(session: Session, asset) -> None:
    """Three invented search results waiting in the demo IP check (idempotent, also on a demo
    seeded before the search existed)."""
    from . import ipcase as ip
    from .db.models import IpCandidate, IpSearch

    case = next((c for c in ip.cases_for(session, asset.id) if c.title.endswith("(synthetic)")), None)
    if case is None or any(s.auto for s in case.searches):
        return
    concepts = [["leak sensor", "gas sensor"], ["energy harvesting", "self-powered"], ["vibration"]]
    search = IpSearch(version_id=ip.current_version(case).id, purpose="fto", source="Synthetic patent database (demo)", auto=True,
                      run_on=date.today(), query="leak sensor / gas sensor; energy harvesting / self-powered; vibration",
                      countries=sorted({a["country"] for a in case.activities}), results=3, recorded_by="demo.pm",
                      detail={"concepts": concepts, "limits": [], "known": [], "known_found": [], "top": 30, "queries": [
                          {"cql": "invented for the demo, nothing was sent", "says": "every concept", "total": 3, "read": 3,
                           "error": None}]})
    case.searches.append(search)
    session.flush()
    for rank, (num, title, who, why) in enumerate((
            ("EP-FAKE-C", "Self-powered gas leak sensor for pipes", "Synthetic Pipe Systems", "every concept"),
            ("EP-FAKE-D", "Vibration energy harvester for sensor nodes", "Synthetic Harvest Works", "2 of 3 concepts"),
            ("EP-FAKE-E", "Optical gas sensor with vibration damping", "Synthetic Optics", "2 of 3 concepts")), start=1):
        case.candidates.append(IpCandidate(search_id=search.id, rank=rank, number=num, title=title, applicants=who, why=why,
                                           abstract="Invented abstract for the demo.", members=[{"number": num, "published": None}],
                                           status="proposed"))
    session.commit()
