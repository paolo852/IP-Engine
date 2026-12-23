"""L2 unified asset schema with provenance per field.

Design notes (each ties to a non-negotiable rule):

* Grounding rule (1): ``Asset`` holds factual fields; ``FieldProvenance`` ties
  each populated factual field to a ``Source``. The repository layer refuses to
  persist a factual field that has no provenance, so "no source -> no claim" is
  enforced by construction rather than reviewer vigilance.
* Licence separation (5): ``Source`` records a ``licence`` and a ``raw_ref``
  *pointer* — never the licensed raw payload itself. Derived signals (``Evidence``)
  live in their own table and reference the source, so we can store/share derived
  signals without republishing licensed raw records.
* Config not code (3): no thresholds or weights live here; this is pure schema.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


class AssetType(str, enum.Enum):
    """Closed set of asset families the Engine ingests (per spec schema)."""

    patent = "patent"
    disclosure = "disclosure"
    software = "software"
    dataset = "dataset"
    thesis = "thesis"
    project_result = "project_result"


class Licence(str, enum.Enum):
    """Provenance licence class — drives licence separation (rule 5).

    ``licensed_*`` sources may only ever be referenced by a pointer; their raw
    payload must not be republished out of the Engine.
    """

    free = "free"  # e.g. EPO OPS, public web
    public = "public"  # open data, public registers
    internal = "internal"  # our organisation's own records
    synthetic = "synthetic"  # dev/test fixtures (no real data, rule 4)
    licensed_dealroom = "licensed_dealroom"
    licensed_patstat = "licensed_patstat"
    # Reserved (migration 0021) for Crunchbase data; the scraper route was switched
    # off. Treated exactly like licensed data (derived aggregates only).
    licensed_crunchbase = "licensed_crunchbase"


# Asset fields that assert facts about the world and therefore REQUIRE grounding.
# Structural/bookkeeping columns (id, asset_type, source_layer, timestamps) are
# excluded: they describe the record, not a sourced claim.
GROUNDABLE_FIELDS: tuple[str, ...] = (
    "title",
    "abstract",
    "claims_or_description",
    "inventors",
    "owners",
    "co_owners",
    "legal_status",
    "key_dates",
    "fee_status",
    "encumbrances",
    "linked_publications",
    "classification_codes",
)


class Source(Base):
    """Where a piece of data came from. Anchor for the grounding rule."""

    __tablename__ = "source"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    # e.g. "epo_ops", "patstat", "dealroom", "manual", "synthetic"
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    licence: Mapped[Licence] = mapped_column(
        Enum(Licence, name="licence"), nullable=False
    )
    # Stable locator for the origin (URI, accession id, file ref). For licensed
    # sources this is a POINTER only — never the raw payload (rule 5).
    locator: Mapped[str] = mapped_column(Text, nullable=False)
    # Optional reference to where the raw payload is held (out-of-band store).
    # Deliberately a pointer/string, not the payload, to keep licensed raw data
    # separable from anything the Engine emits.
    raw_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    retrieved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    provenance: Mapped[list["FieldProvenance"]] = relationship(
        back_populates="source", cascade="all, delete-orphan"
    )

    def is_licensed(self) -> bool:
        return self.licence.value.startswith("licensed_")


class Asset(Base):
    """A single intellectual asset — the L2 single source of truth.

    Array/struct fields use JSONB. Provenance for each populated factual field is
    held in ``field_provenance`` (one or more rows per field, allowing corroborating
    sources), not inline, so a field can be re-sourced without rewriting the asset.
    """

    __tablename__ = "asset"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_type: Mapped[AssetType] = mapped_column(
        Enum(AssetType, name="asset_type"), nullable=False
    )
    # Origin layer/connector, e.g. "L1.epo_ops". Bookkeeping, not a sourced claim.
    source_layer: Mapped[str] = mapped_column(String(128), nullable=False)

    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    abstract: Mapped[str | None] = mapped_column(Text, nullable=True)
    claims_or_description: Mapped[str | None] = mapped_column(Text, nullable=True)

    inventors: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    owners: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    co_owners: Mapped[list | None] = mapped_column(JSONB, nullable=True)

    legal_status: Mapped[str | None] = mapped_column(String(128), nullable=True)
    key_dates: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    fee_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    encumbrances: Mapped[str | None] = mapped_column(Text, nullable=True)
    linked_publications: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Patent classification symbols (IPC/CPC), e.g. ["G02B 6/12", "H04B 10/00"].
    # A language-independent definition of the asset's field, used by S2 to size
    # the technical neighbourhood by class as well as by problem-space text.
    classification_codes: Mapped[list | None] = mapped_column(JSONB, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    provenance: Mapped[list["FieldProvenance"]] = relationship(
        back_populates="asset",
        cascade="all, delete-orphan",
        order_by="FieldProvenance.field_name",
    )
    evidence: Mapped[list["Evidence"]] = relationship(
        back_populates="asset", cascade="all, delete-orphan"
    )

    def populated_groundable_fields(self) -> list[str]:
        """Factual fields that hold a (non-null, non-empty) value right now."""
        populated: list[str] = []
        for name in GROUNDABLE_FIELDS:
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, (str, list, dict)) and len(value) == 0:
                continue
            populated.append(name)
        return populated


class FieldProvenance(Base):
    """Pointer from one Asset field to a Source — the grounding rule made physical.

    A field may have several rows (multiple corroborating sources). The unique
    constraint stops the same (asset, field, source) triple being recorded twice.
    """

    __tablename__ = "field_provenance"
    __table_args__ = (
        UniqueConstraint(
            "asset_id", "field_name", "source_id", name="uq_field_provenance"
        ),
        Index("ix_field_provenance_asset", "asset_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("source.id", ondelete="RESTRICT"), nullable=False
    )
    # The Asset attribute this provenance backs, e.g. "title" or "key_dates".
    field_name: Mapped[str] = mapped_column(String(128), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship(back_populates="provenance")
    source: Mapped[Source] = relationship(back_populates="provenance")


class Evidence(Base):
    """A normalised, derived signal record (the common cross-stream shape).

    Streams S1–S4 (later slices) all reduce to this: source, date, match-strength,
    snippet, link. Kept in its own table to keep DERIVED signals separable from
    licensed raw data (rule 5) — this is the store the Engine may emit from.
    """

    __tablename__ = "evidence"
    __table_args__ = (
        CheckConstraint(
            "match_strength >= 0.0 AND match_strength <= 1.0",
            name="ck_evidence_match_strength_unit",
        ),
        Index("ix_evidence_asset", "asset_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("source.id", ondelete="RESTRICT"), nullable=False
    )
    # Which of the four streams produced this, e.g. "S2_patents". Free-text now;
    # constrained when streams land.
    stream: Mapped[str | None] = mapped_column(String(32), nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    match_strength: Mapped[float | None] = mapped_column(Float, nullable=True)
    snippet: Mapped[str | None] = mapped_column(Text, nullable=True)
    link: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship(back_populates="evidence")
    source: Mapped[Source] = relationship()


class AssetProfile(Base):
    """A grounded, structured profile derived by the L3 LLM profiling service.

    A DERIVED signal (rule 5): stored separately from raw asset text, attributed
    to an LLM-enrichment ``Source`` (licence=internal). The grounding for each
    statement lives in ``profile_grounding`` so a profile sentence is never
    emitted without a verbatim quote tying it back to a source field (rule 1).
    """

    __tablename__ = "asset_profile"
    __table_args__ = (
        UniqueConstraint("asset_id", name="uq_asset_profile_asset"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    source_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("source.id", ondelete="RESTRICT"), nullable=False
    )
    problem: Mapped[str] = mapped_column(Text, nullable=False)
    solution: Mapped[str] = mapped_column(Text, nullable=False)
    applications: Mapped[list] = mapped_column(JSONB, nullable=False)
    query_terms: Mapped[list] = mapped_column(JSONB, nullable=False)
    technology_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # [{application, end_customer, use_case, industry_terms}] — the structured
    # market decomposition (E1). The market reading that drives the streams.
    candidate_applications: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship()
    source: Mapped[Source] = relationship()
    grounding: Mapped[list["ProfileGrounding"]] = relationship(
        back_populates="profile",
        cascade="all, delete-orphan",
        order_by="ProfileGrounding.field_name",
    )


class ProfileGrounding(Base):
    """One profile statement's verbatim quote + the asset field it was found in.

    This is the grounding scaffolding made physical: each row proves a generated
    statement is supported by an exact span of the asset's own (already-grounded)
    text.
    """

    __tablename__ = "profile_grounding"
    __table_args__ = (Index("ix_profile_grounding_profile", "profile_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset_profile.id", ondelete="CASCADE"), nullable=False
    )
    # The profile statement this grounds, e.g. "problem" or "application[0]".
    field_name: Mapped[str] = mapped_column(String(64), nullable=False)
    supporting_quote: Mapped[str] = mapped_column(Text, nullable=False)
    # The asset field the quote was located in, e.g. "claims_or_description".
    source_field: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    profile: Mapped[AssetProfile] = relationship(back_populates="grounding")


class DecisionType(str, enum.Enum):
    """The committee's chosen action for an asset. Humans decide; we record."""

    sprint = "sprint"
    license = "license"
    park = "park"
    hold = "hold"
    reject = "reject"


class OutcomeType(str, enum.Enum):
    """The realised real-world result, recorded later (feeds recalibration)."""

    pending = "pending"
    in_progress = "in_progress"
    spun_out = "spun_out"
    licensed = "licensed"
    parked = "parked"
    abandoned = "abandoned"


class CommitteeDecision(Base):
    """A governance record of the committee's decision on an asset.

    Snapshots the Engine's recommendation at decision time (routing + score) so
    quarterly recalibration can compare the Engine's signal against the human
    decision and the eventual outcome. This is a human input with an actor +
    timestamp, not a factual claim the Engine emits.
    """

    __tablename__ = "committee_decision"
    __table_args__ = (Index("ix_committee_decision_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    decision: Mapped[DecisionType] = mapped_column(
        Enum(DecisionType, name="decision_type"), nullable=False
    )
    # The Engine's recommendation at the moment of decision (nullable snapshot).
    engine_routing: Mapped[str | None] = mapped_column(String(32), nullable=True)
    engine_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    engine_coverage: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Step 4 path on the routing matrix (forge.routing.PATHS) + the cell chosen,
    # the named sprint lead, and the Engine's suggestion at that moment (so the
    # Engine-committee agreement rate can be measured in "Learn").
    path: Mapped[str | None] = mapped_column(String(32), nullable=True)
    readiness: Mapped[str | None] = mapped_column(String(16), nullable=True)
    vehicle: Mapped[str | None] = mapped_column(String(16), nullable=True)
    sprint_lead: Mapped[str | None] = mapped_column(String(128), nullable=True)
    engine_path: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by: Mapped[str] = mapped_column(String(128), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship()


class AssetOutcome(Base):
    """The realised outcome for an asset, recorded when known. Feeds recalibration."""

    __tablename__ = "asset_outcome"
    __table_args__ = (Index("ix_asset_outcome_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    # Optional link to the decision this outcome followed from.
    decision_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("committee_decision.id", ondelete="SET NULL"), nullable=True
    )
    outcome: Mapped[OutcomeType] = mapped_column(
        Enum(OutcomeType, name="outcome_type"), nullable=False
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    recorded_by: Mapped[str] = mapped_column(String(128), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship()
    decision: Mapped[CommitteeDecision | None] = relationship()


class AssetScore(Base):
    """The latest persisted ventureability score for an asset (engine output).

    One row per asset (replaced on re-score). Stores the overall value, coverage,
    the corroboration routing, and the per-dimension breakdown so the dashboard
    and clustering can rank on live engine scores without re-running the pipeline.
    A derived signal — explainable, not a human decision.
    """

    __tablename__ = "asset_score"
    __table_args__ = (UniqueConstraint("asset_id", name="uq_asset_score_asset"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    ventureability: Mapped[float | None] = mapped_column(Float, nullable=True)
    coverage: Mapped[float] = mapped_column(Float, nullable=False)
    routing: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # [{dimension, value, rationale}] — the explainable breakdown.
    dimensions: Mapped[list] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship()


class AssetSynthesis(Base):
    """The decision-oriented reading the committee sees first (L5 output).

    Generated by an LLM AFTER the streams/scoring run, from the engine's OWN
    derived signals (score, routing, evidence) — never from raw invention text.
    It is advisory/analysis (not a grounded factual claim and not a human
    decision): a one-line recommendation, a short market-framed reading, and the
    open questions the first sprint gate must answer. One row per asset, replaced
    on re-run. Absent when no capable LLM produced it (e.g. offline demo).
    """

    __tablename__ = "asset_synthesis"
    __table_args__ = (UniqueConstraint("asset_id", name="uq_asset_synthesis_asset"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    recommendation: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    open_questions: Mapped[list] = mapped_column(JSONB, nullable=False)
    # The engine signals the synthesis was derived from, for transparency.
    basis: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship()


class RecalibrationLog(Base):
    """An audit record of one quarterly recalibration run.

    Recalibration only *proposes* (humans decide whether to retune). Each run
    captures the sample it analysed, the calibration statistics, the proposed
    cutoff, the verdict, and a snapshot of the weights in force — so every
    recommendation is reproducible and auditable.
    """

    __tablename__ = "recalibration_log"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sample_size: Mapped[int] = mapped_column(Integer, nullable=False)
    good_count: Mapped[int] = mapped_column(Integer, nullable=False)
    bad_count: Mapped[int] = mapped_column(Integer, nullable=False)
    mean_score_good: Mapped[float | None] = mapped_column(Float, nullable=True)
    mean_score_bad: Mapped[float | None] = mapped_column(Float, nullable=True)
    separation: Mapped[float | None] = mapped_column(Float, nullable=True)
    recommended_cutoff: Mapped[float | None] = mapped_column(Float, nullable=True)
    verdict: Mapped[str] = mapped_column(String(32), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    weights_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # T32: the usefulness numbers in force when this run was made (attribution,
    # fit-gate conversion, diagnosis accuracy, rank metrics with intervals).
    usefulness: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


# ---------------------------------------------------------------------------
# Relationship Graph (T10) — the data pillar that makes need hypotheses
# specific and reachable. A relationship is a FACT (company X collaborated with
# our unit on project Y), so it carries a source pointer and a source_layer
# (0 public / 1 registered / 2 tacit). Contacts (personal data) are isolated in
# their own table behind stricter access (see governance.assert_contact_access).
# ---------------------------------------------------------------------------
class RelationshipType(str, enum.Enum):
    """How a company is tied to the university (per spec schema)."""

    research_contract = "research_contract"
    collaborative_project = "collaborative_project"
    spin_off = "spin_off"
    industrial_phd = "industrial_phd"
    lab_sponsor = "lab_sponsor"
    alumni_employer = "alumni_employer"
    committee_member = "committee_member"
    other = "other"


class Strength(str, enum.Enum):
    """Qualitative strength of a relationship or a need hypothesis."""

    weak = "weak"
    medium = "medium"
    strong = "strong"


class Company(Base):
    """A company node in the Relationship Graph.

    ``normalized_name`` is the entity-resolution key (lower-cased, legal-suffix
    stripped) and is unique, so re-ingesting the same firm merges rather than
    duplicates. ``registry_id`` (PIC/VAT), when present, is the stronger match and
    is resolved first by the repository.
    """

    __tablename__ = "company"
    __table_args__ = (
        UniqueConstraint("normalized_name", name="uq_company_normalized_name"),
        Index("ix_company_registry", "registry_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(256), nullable=False)
    registry_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sector: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size: Mapped[str | None] = mapped_column(String(32), nullable=True)
    country: Mapped[str | None] = mapped_column(String(8), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    relationships: Mapped[list["Relationship"]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )
    contacts: Mapped[list["Contact"]] = relationship(
        back_populates="company", cascade="all, delete-orphan"
    )


class Relationship(Base):
    """One tie between a company and the university, from one source layer."""

    __tablename__ = "relationship"
    __table_args__ = (
        # A given tie (company, type, topic, source) is recorded once — re-runs
        # of a Layer-0 population are idempotent.
        UniqueConstraint(
            "company_id", "type", "topic", "source_ref", name="uq_relationship_dedup"
        ),
        Index("ix_relationship_company", "company_id"),
        Index("ix_relationship_asset", "asset_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    university_unit: Mapped[str | None] = mapped_column(String(256), nullable=True)
    type: Mapped[RelationshipType] = mapped_column(
        Enum(RelationshipType, name="relationship_type"), nullable=False
    )
    topic: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    end_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    strength: Mapped[Strength] = mapped_column(
        Enum(Strength, name="strength"), nullable=False, default=Strength.medium
    )
    # 0 = public (e.g. CORDIS), 1 = registered (internal CSV), 2 = tacit (form).
    source_layer: Mapped[int] = mapped_column(Integer, nullable=False)
    # Pointer to the origin fact (e.g. "cordis:project:101001234") — grounding.
    source_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Layer 2 (tacit, "I know this company"): who said so, for which asset entering
    # matching, how they know the firm (company-level only — no personal data), and
    # who verified it. An unverified tacit tie is shown as "to verify".
    asset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("asset.id", ondelete="SET NULL", name="fk_relationship_asset"), nullable=True
    )
    reported_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    how_known: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    company: Mapped[Company] = relationship(back_populates="relationships")


class Track(str, enum.Enum):
    """Which side of the market a need hypothesis addresses (dual-track)."""

    customer = "customer"  # a firm that HAS the problem
    producer = "producer"  # a firm that would MAKE/sell the solution


class NeedHypothesis(Base):
    """A FALSIFIABLE hypothesis that a company has a need this asset could serve.

    Generated by matching an asset's candidate applications against the
    Relationship Graph. It is only ever a HYPOTHESIS (rule 4): it becomes a real
    need only after a human validation records ``need_confirmed``. Every hypothesis
    carries the evidence it was derived from (grounding) and a strength from the
    convergence of graph tie + shared market terms + corroborating signals. One row
    per (asset, company, track), replaced on re-generation.
    """

    __tablename__ = "need_hypothesis"
    __table_args__ = (
        UniqueConstraint("asset_id", "company_id", "track", name="uq_need_hypothesis"),
        Index("ix_need_hypothesis_asset", "asset_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    hypothesised_need: Mapped[str] = mapped_column(Text, nullable=False)
    track: Mapped[Track] = mapped_column(Enum(Track, name="track"), nullable=False)
    strength: Mapped[Strength] = mapped_column(
        Enum(Strength, name="strength"), nullable=False
    )
    # [{kind, ref, detail}] — what grounds the hypothesis (graph tie, terms, signal).
    evidence: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship()
    company: Mapped[Company] = relationship()


class NeedOutcome(str, enum.Enum):
    """The result of a human validation of a need hypothesis (rule 4)."""

    need_confirmed = "need_confirmed"
    need_denied = "need_denied"
    no_response = "no_response"


class NeedValidation(Base):
    """A human validation of a need hypothesis, from the company (the NEED axis).

    This is what turns a hypothesis into a (dis)confirmed need — a hypothesis is
    only ever a hypothesis until this exists (rule 4). Append-only history; the
    latest per (asset, company, track) is what routing reads.
    """

    __tablename__ = "need_validation"
    __table_args__ = (Index("ix_need_validation_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    track: Mapped[Track] = mapped_column(Enum(Track, name="track"), nullable=False)
    outcome: Mapped[NeedOutcome] = mapped_column(
        Enum(NeedOutcome, name="need_outcome"), nullable=False
    )
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    validated_by: Mapped[str] = mapped_column(String(128), nullable=False)
    # -- the FIT RECORD (Excellence §1.2.3, Step 3) — what the interview must
    # establish before the fit gate can pass. The interviewee is recorded by role
    # only; personal contact data stays in the restricted contact register.
    adopter_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    interviewee_role: Mapped[str | None] = mapped_column(String(128), nullable=True)
    interview_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    problem: Mapped[str | None] = mapped_column(Text, nullable=True)
    current_alternative: Mapped[str | None] = mapped_column(Text, nullable=True)
    consequence: Mapped[str | None] = mapped_column(Text, nullable=True)
    performance_required: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision_maker: Mapped[str | None] = mapped_column(String(256), nullable=True)
    why_asset_fits: Mapped[str | None] = mapped_column(Text, nullable=True)
    technical_gaps: Mapped[str | None] = mapped_column(Text, nullable=True)
    company_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Recorded separately from the need itself: can the company trial, buy, license?
    can_trial: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    can_buy: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    can_license: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship()
    company: Mapped[Company] = relationship()


class InventorTrlCheck(Base):
    """The inventor's TRL band for an asset (the TRL axis).

    The Engine GENERATES the TRL micro-questionnaire but NEVER estimates TRL — it
    comes from the inventor (rule 5). We store the inventor's band and the evidence
    they reported; the high/low reading used by routing is a deterministic
    interpretation of that answer, not an estimate. Append-only; latest wins.
    """

    __tablename__ = "inventor_trl_check"
    __table_args__ = (Index("ix_inventor_trl_check_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    trl_band: Mapped[str] = mapped_column(String(16), nullable=False)
    # {prototype?: bool, real_case_tested?: bool, simulation_only?: bool}
    evidence: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    recorded_by: Mapped[str] = mapped_column(String(128), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship()


class AssetRouting(Base):
    """The Engine's routing SUGGESTION for an asset (Excellence §1.2.4, Step 4).

    After the fit gate the committee picks a path on a 2x2 matrix — asset
    readiness (ready to transact / further development) x exploitation vehicle
    (existing company / new company) -> Licensing / Co-development / Venture /
    Maturation sprint — or park, watch, release. The Engine pre-fills the matrix
    from the fit records and the inventor's TRL band, explaining why; it never
    decides. Recomputed in place, one row per asset. Values validated in
    forge.routing.
    """

    __tablename__ = "asset_routing"
    __table_args__ = (UniqueConstraint("asset_id", name="uq_asset_routing_asset"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # pending | ready
    vehicle: Mapped[str | None] = mapped_column(String(16), nullable=True)  # existing | new
    readiness: Mapped[str | None] = mapped_column(String(16), nullable=True)  # ready | development
    suggested_path: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship()


class DiagnosisSnapshot(Base):
    """The dormancy diagnosis AS IT WAS when it informed a decision.

    Validation must compare outcomes with what the engine said BEFORE the outcome
    was known — recomputing today would leak later data (e.g. a need denied after
    the asset was parked) and flatter the rules. ``findings`` maps barrier id ->
    status (indicated / clear / unknown). Append-only.
    """

    __tablename__ = "diagnosis_snapshot"
    __table_args__ = (Index("ix_diagnosis_snapshot_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    taken_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)  # decision | manual
    findings: Mapped[dict] = mapped_column(JSONB, nullable=False)

    asset: Mapped[Asset] = relationship()


class DiagnosisValidationLog(Base):
    """Audit record of one diagnosis-validation run (proposes only; humans decide)."""

    __tablename__ = "diagnosis_validation_log"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    run_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    evaluable: Mapped[int] = mapped_column(Integer, nullable=False)
    not_evaluable: Mapped[int] = mapped_column(Integer, nullable=False)
    # [{barrier, indicated_bad, indicated_good, clear_bad, clear_good, lift, verdict}]
    results: Mapped[list] = mapped_column(JSONB, nullable=False)
    # thresholds + rule config in force, so every verdict is reproducible
    config_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)


class Contact(Base):
    """A person at a company — RESTRICTED personal data (GDPR).

    Isolated in its own table behind stricter access; company-level matching must
    work without it. ``lawful_basis`` records whether a lawful basis to hold/reveal
    this contact exists (enforced by governance.assert_contact_access).
    """

    __tablename__ = "contact"
    __table_args__ = (Index("ix_contact_company", "company_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("company.id", ondelete="CASCADE"), nullable=False
    )
    person: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str | None] = mapped_column(String(128), nullable=True)
    email: Mapped[str | None] = mapped_column(String(256), nullable=True)
    lawful_basis: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )

    company: Mapped[Company] = relationship(back_populates="contacts")



# ---------------------------------------------------------------------------
# The FORGE five-step flow (Excellence §1.2): Screen -> Map adopters -> Validate
# (fit gate) -> Decide -> Execute, plus park / watch / release. The stage is
# persisted and every transition is logged (the decision log the method's
# "Learn" step reads). Values are validated in forge.workflow, stored as text.
# ---------------------------------------------------------------------------
class AssetStage(Base):
    """Where an asset currently is in the five-step flow (one row per asset)."""

    __tablename__ = "asset_stage"
    __table_args__ = (UniqueConstraint("asset_id", name="uq_asset_stage_asset"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    wave: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # "stock" = dormant IP (five steps); "new_ip" = light track at IP creation
    # (Excellence §1.2.5), whose day-zero brief replaces steps 1-2.
    track: Mapped[str] = mapped_column(String(16), nullable=False, default="stock")
    trigger: Mapped[str | None] = mapped_column(String(32), nullable=True)  # disclosure|doctoral|project_end
    owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    next_step: Mapped[str | None] = mapped_column(Text, nullable=True)
    deadline: Mapped[date | None] = mapped_column(Date, nullable=True)  # e.g. PhD end, consortium end
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    asset: Mapped[Asset] = relationship()


class StageEvent(Base):
    """One transition in the flow: who moved the asset, from where, to where, why."""

    __tablename__ = "stage_event"
    __table_args__ = (Index("ix_stage_event_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    from_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_stage: Mapped[str] = mapped_column(String(32), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class ScreeningCheck(Base):
    """Step 1: the TTO's confirmation of an Engine-screened asset.

    "Public visibility or an absence of public licensing information will never be
    treated as proof of dormancy": the TTO confirms the real status and the rights,
    names the person who holds the know-how, and confirms or corrects the reason
    for inactivity the Engine proposed. Append-only; the latest counts.
    """

    __tablename__ = "screening_check"
    __table_args__ = (Index("ix_screening_check_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    # stalled | active_development | incomplete_record | non_commercial
    dormancy_status: Mapped[str] = mapped_column(String(32), nullable=False)
    # clear | co_ownership_unresolved | restricted | unknown
    rights_status: Mapped[str] = mapped_column(String(32), nullable=False)
    know_how_holder: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # a diagnosis barrier id, "other", or "unknown" (stays open until checked)
    inactivity_reason: Mapped[str] = mapped_column(String(64), nullable=False)
    # engine_confirmed | corrected | unknown
    reason_source: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked_by: Mapped[str] = mapped_column(String(128), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )


class ParkRecord(Base):
    """Park / watch / release, with the condition that would reopen the case.

    "A park record specifies the reason, evidence, review date and a testable
    condition for reconsideration." Release needs the university's approval.
    """

    __tablename__ = "park_record"
    __table_args__ = (Index("ix_park_record_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # park | watch | release
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    condition: Mapped[str | None] = mapped_column(Text, nullable=True)
    review_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    watch_until: Mapped[date | None] = mapped_column(Date, nullable=True)  # 24-month cap
    owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)  # release
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    asset: Mapped[Asset] = relationship()


class Sprint(Base):
    """Step 5: a time-boxed programme with ONE defined output and dated gates.

    "Each path is run as a sprint … with gates at which the case can continue,
    change route or stop." Gates are generated from config/sprints.yaml when the
    committee routes the asset; the committee names the lead.
    """

    __tablename__ = "sprint"
    __table_args__ = (Index("ix_sprint_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    path: Mapped[str] = mapped_column(String(32), nullable=False)
    lead: Mapped[str] = mapped_column(String(128), nullable=False)
    started_on: Mapped[date] = mapped_column(Date, nullable=False)
    due_on: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # running|completed|stopped|rerouted
    expected_output: Mapped[str] = mapped_column(Text, nullable=False)
    output: Mapped[str | None] = mapped_column(Text, nullable=True)  # what was actually achieved
    ended_on: Mapped[date | None] = mapped_column(Date, nullable=True)

    gates: Mapped[list["SprintGate"]] = relationship(
        back_populates="sprint", cascade="all, delete-orphan", order_by="SprintGate.seq"
    )


class SprintGate(Base):
    __tablename__ = "sprint_gate"
    __table_args__ = (Index("ix_sprint_gate_sprint", "sprint_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    sprint_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sprint.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    due_on: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # pending|passed|stopped|rerouted
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    sprint: Mapped[Sprint] = relationship(back_populates="gates")



class RenewalDecision(Base):
    """An explicit decision at a patent renewal deadline (Excellence §1.2.4/§1.2.5).

    "Each patent renewal deadline becomes an explicit decision informed by the
    latest market evidence." The evidence shown at decision time is snapshotted.
    Release needs the university's approval.
    """

    __tablename__ = "renewal_decision"
    __table_args__ = (UniqueConstraint("asset_id", "due_on", name="uq_renewal_decision_due"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    due_on: Mapped[date] = mapped_column(Date, nullable=False)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)  # renew|renew_narrowed|let_lapse|release
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    engine_suggestion: Mapped[str | None] = mapped_column(String(32), nullable=True)
    evidence: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decided_by: Mapped[str] = mapped_column(String(128), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class FilingDecision(Base):
    """At disclosure: the TTO's filing decision informed by the day-zero brief.

    "The TTO uses it to decide whether, where and how broadly to file … Filing
    authority remains institutional."
    """

    __tablename__ = "filing_decision"
    __table_args__ = (Index("ix_filing_decision_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    decision: Mapped[str] = mapped_column(String(32), nullable=False)  # file|file_narrow|defer|do_not_file
    territories: Mapped[str | None] = mapped_column(String(256), nullable=True)
    scope_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    early_adopters: Mapped[str | None] = mapped_column(Text, nullable=True)  # who to contact early
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by: Mapped[str] = mapped_column(String(128), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


# ---------------------------------------------------------------------------
# Matching Workspace (Excellence §1.2.2): Need / Capability / Match. The shared
# space where researcher, TTO and venture builder discuss and decide around a
# market need. Values validated in forge.workspace; stored as text.
# ---------------------------------------------------------------------------
class WsNeed(Base):
    """A problem brought by a company. AI-prepared drafts become Needs only after
    a person validates them; a validated Need without a solution stays open as a
    brief for research groups."""

    __tablename__ = "ws_need"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    problem: Mapped[str] = mapped_column(Text, nullable=False)
    company_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("company.id", ondelete="SET NULL"), nullable=True
    )
    company_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    sector: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)  # interview|partner_channel|ai_draft
    source_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # draft|validated|closed
    terms: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    entered_by: Mapped[str] = mapped_column(String(128), nullable=False)
    validated_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # triage: a submission a person decided not to take on, and why
    dismissed_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    company: Mapped[Company | None] = relationship()


class WsCapability(Base):
    """A competence, research line, disclosure, result, thesis or project of the
    university — optionally linked to an asset in the store. Pre-disclosure
    capabilities are confidential."""

    __tablename__ = "ws_capability"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    asset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("asset.id", ondelete="SET NULL"), nullable=True
    )
    group_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    confidential: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    terms: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    opened_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    asset: Mapped[Asset | None] = relationship()


class WsMatch(Base):
    """The link between a Need and a Capability, where the conversation and every
    decision are recorded. Moves through explicit states (proposed, in dialogue,
    direction decided, in development, converted, archived with a reason)."""

    __tablename__ = "ws_match"
    __table_args__ = (UniqueConstraint("need_id", "capability_id", name="uq_ws_match_pair"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    need_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ws_need.id", ondelete="CASCADE"), nullable=False)
    capability_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ws_capability.id", ondelete="CASCADE"), nullable=False
    )
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str | None] = mapped_column(Text, nullable=True)
    archive_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    proposed_by: Mapped[str] = mapped_column(String(128), nullable=False)  # "engine" or a person
    shared_terms: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    need: Mapped[WsNeed] = relationship()
    capability: Mapped[WsCapability] = relationship()
    events: Mapped[list["WsMatchEvent"]] = relationship(
        back_populates="match", cascade="all, delete-orphan", order_by="WsMatchEvent.at"
    )


class WsMatchEvent(Base):
    """One entry in a Match's record: a conversation note or a state change."""

    __tablename__ = "ws_match_event"
    __table_args__ = (Index("ix_ws_match_event_match", "match_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    match_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ws_match.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # note | state
    from_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    match: Mapped[WsMatch] = relationship(back_populates="events")


class Snooze(Base):
    """A person put a work item aside until a date. It comes back on that date,
    or earlier when the item changes (new evidence / a new next action), detected
    through ``fingerprint``. Snoozing never changes the item itself."""

    __tablename__ = "snooze"
    __table_args__ = (Index("ix_snooze_key_person", "item_key", "person"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    item_key: Mapped[str] = mapped_column(String(160), nullable=False)
    person: Mapped[str] = mapped_column(String(128), nullable=False)
    until: Mapped[date] = mapped_column(Date, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class FollowUp(Base):
    """A follow-up sent to an adopter that has not answered (Step 3): who chased,
    when, and by when a reply is expected. Company-level only — no personal data;
    the person contacted stays in the restricted contact register. Answered when
    a newer fit record for that company exists; it never changes the fit record."""

    __tablename__ = "follow_up"
    __table_args__ = (Index("ix_follow_up_asset_company", "asset_id", "company_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("asset.id", ondelete="CASCADE"), nullable=False)
    company_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("company.id", ondelete="CASCADE"), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)  # email | phone | meeting | other
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reply_by: Mapped[date] = mapped_column(Date, nullable=False)
    sent_by: Mapped[str] = mapped_column(String(128), nullable=False)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    company: Mapped[Company] = relationship()


class AssetDocument(Base):
    """One dated document in an asset's dossier (reliability plan T25).

    Kind and date say what the document is and when it was true; ``confidentiality``
    says who may see it (public / internal / confidential — confidential only for
    view_confidential and the uploader). ``sha256`` identifies the file; the text is
    kept so every fact read from it can be re-checked against its quote. The licence
    lives on ``source`` (development: synthetic/public only, rule 6)."""

    __tablename__ = "asset_document"
    __table_args__ = (Index("ix_asset_document_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("asset.id", ondelete="CASCADE"), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("source.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    doc_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    confidentiality: Mapped[str] = mapped_column(String(16), nullable=False, default="internal")
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    read_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    read_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    uploaded_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    source: Mapped[Source] = relationship()
    facts: Mapped[list["DossierFact"]] = relationship(back_populates="document", cascade="all, delete-orphan",
                                                      order_by="DossierFact.created_at")


class DossierFact(Base):
    """A dated fact read from a dossier document, with the verbatim quote that shows
    it (rule 1). ``origin`` says who stated it: the Engine (llm) or a person (manual)
    — the attribution the reliability plan measures. A rejected fact is kept, marked
    with who rejected it, so the Engine's precision can be counted."""

    __tablename__ = "dossier_fact"
    __table_args__ = (Index("ix_dossier_fact_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("asset.id", ondelete="CASCADE"), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("asset_document.id", ondelete="CASCADE"),
                                                   nullable=False)
    fact_type: Mapped[str] = mapped_column(String(32), nullable=False)
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    quote: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    fact_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)  # llm | manual
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")  # active | rejected
    rejected_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    rejected_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    document: Mapped[AssetDocument] = relationship(back_populates="facts")


class AssessmentItem(Base):
    """One line of the technology assessment card (reliability plan T26) that the
    Engine reads from the asset's own text or a dossier document: the core function,
    an advantage over a NAMED alternative, or a limit — each with the verbatim quote
    and the source it comes from (rule 1). ``basis`` says whether the source only
    claims it (patent, disclosure) or reports it (test report, deliverable…).
    Performance and missing evidence are not stored here: they are computed from the
    dossier facts and the record (inventor TRL check, screening) every time."""

    __tablename__ = "assessment_item"
    __table_args__ = (Index("ix_assessment_item_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("asset.id", ondelete="CASCADE"), nullable=False)
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("asset_document.id", ondelete="CASCADE"), nullable=True)
    section: Mapped[str] = mapped_column(String(16), nullable=False)  # function | advantage | limit
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    quote: Mapped[str] = mapped_column(Text, nullable=False)
    source_ref: Mapped[str] = mapped_column(String(80), nullable=False)  # asset:<field> | document:<id>
    compared_with: Mapped[str | None] = mapped_column(Text, nullable=True)
    basis: Mapped[str] = mapped_column(String(16), nullable=False)  # claimed | reported
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="llm")
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    rejected_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    rejected_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    document: Mapped[AssetDocument | None] = relationship()


class Opportunity(Base):
    """One candidate application read as an industrial opportunity (reliability plan T27).

    ``fields`` holds industrial_process, problem, current_solution, current_limits and
    value, each ``{value, quote, source_ref, status: sourced|assumed, by, note}``: a
    value whose quote is not found in a stored source is kept only as an ASSUMPTION
    ("assumed — to verify", rule 4), never as a fact. ``requirement`` is the minimum
    performance the application needs (metric, threshold, unit, direction) with the
    same sourcing; the gap to demonstrated performance is computed from the dossier
    each time, not stored. ``inventors_use`` is the quote showing the inventors' own
    texts mention this use; without it the application is flagged as proposed beyond
    the inventors'. ``by`` per field records Engine vs person (attribution)."""

    __tablename__ = "opportunity"
    __table_args__ = (Index("ix_opportunity_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("asset.id", ondelete="CASCADE"), nullable=False)
    application: Mapped[str] = mapped_column(Text, nullable=False)
    fields: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    requirement: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    inventors_use: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")  # active | rejected
    rejected_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    rejected_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CompanyCandidate(Base):
    """A company found OUTSIDE the university's graph for one application (reliability
    plan T28), from a free public source only: a for-profit participant of an EU
    project on the same problem (CORDIS) or the applicant of a neighbouring patent
    (EPO OPS). Each carries a role and the evidence (project / patent, with link) that
    makes the reason verifiable. Never from model memory: no LLM writes a name here.

    A candidate is not on the adopter lists until a person promotes it (it then
    becomes a weak lead to test in an interview, rule 4); a dismissed one is kept so it
    is not proposed again."""

    __tablename__ = "company_candidate"
    __table_args__ = (Index("ix_company_candidate_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("asset.id", ondelete="CASCADE"), nullable=False)
    application: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_name: Mapped[str] = mapped_column(Text, nullable=False)
    country: Mapped[str | None] = mapped_column(String(2), nullable=True)
    sme: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)  # cordis | epo_ops
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    evidence: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)  # [{ref, link, title, date}]
    score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    company_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("company.id", ondelete="SET NULL"),
                                                         nullable=True)  # already in the graph
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="candidate")
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decided_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    company: Mapped[Company | None] = relationship()


class EvaluationRun(Base):
    """An assessment replayed "as of" a past date (reliability plan T31).

    Every input is admitted only if it is dated on or before ``as_of``; the ledger
    lists what was admitted and what was left out, with the reason, and the result was
    checked for leaks before it was stored. The manifest freezes what produced it
    (engine version, config hashes, models and prompt versions behind the admitted
    inputs, source counts) so the run can be audited and repeated."""

    __tablename__ = "evaluation_run"
    __table_args__ = (Index("ix_evaluation_run_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("asset.id", ondelete="CASCADE"), nullable=False)
    as_of: Mapped[date] = mapped_column(Date, nullable=False)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False)
    ledger: Mapped[list] = mapped_column(JSONB, nullable=False)
    manifest: Mapped[dict] = mapped_column(JSONB, nullable=False)
    leak_check: Mapped[str] = mapped_column(String(16), nullable=False)  # passed
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class UserAccount(Base):
    """A person who signs in to the web UI (T33). The role names a set of permissions in
    governance.yaml. Only what sign-in needs is kept: a username, an optional display name
    and a salted scrypt hash — never the password, never an e-mail address."""

    __tablename__ = "user_account"
    __table_args__ = (UniqueConstraint("username", name="uq_user_account_username"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    failed_logins: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class UserSession(Base):
    """One sign-in. The browser holds a random token; only its SHA-256 is stored, so a
    database leak does not hand out live sessions. Signing out or disabling the account
    revokes it."""

    __tablename__ = "user_session"
    __table_args__ = (UniqueConstraint("token_hash", name="uq_user_session_token"),
                      Index("ix_user_session_user", "user_id"))

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("user_account.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[UserAccount] = relationship()


class AuthEvent(Base):
    """Access log (T33): sign-ins, failures, lockouts, sign-outs and every change to an
    account, with who did it. Append-only; no IP addresses or passwords are kept."""

    __tablename__ = "auth_event"
    __table_args__ = (Index("ix_auth_event_at", "at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    event: Mapped[str] = mapped_column(String(32), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)


class Pilot(Base):
    """A retrospective pilot (T34): past cases with a known outcome, assessed as of a date
    before it. ``registration`` freezes, before anything runs, the cases, their split into a
    calibration and a test group (seeded) and the configuration in force; ``frozen_hashes``
    is the configuration fixed after calibration, the only one allowed on the test group."""

    __tablename__ = "pilot"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    seed: Mapped[int] = mapped_column(Integer, nullable=False)
    registration: Mapped[dict] = mapped_column(JSONB, nullable=False)
    frozen_hashes: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    frozen_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    frozen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    cases: Mapped[list["PilotCase"]] = relationship(back_populates="pilot", cascade="all, delete-orphan",
                                                    order_by="PilotCase.reference")


class PilotCase(Base):
    """One past case: the asset, the assessment date, the known outcome (hidden from the Engine)
    and its source; the group it was drawn into; the run made for it; an expert's blind call."""

    __tablename__ = "pilot_case"
    __table_args__ = (UniqueConstraint("pilot_id", "asset_id", name="uq_pilot_case_asset"),
                      Index("ix_pilot_case_pilot", "pilot_id"))

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    pilot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pilot.id", ondelete="CASCADE"), nullable=False)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("asset.id", ondelete="CASCADE"), nullable=False)
    reference: Mapped[str] = mapped_column(String(200), nullable=False)
    as_of: Mapped[date] = mapped_column(Date, nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    outcome_date: Mapped[date] = mapped_column(Date, nullable=False)
    outcome_source: Mapped[str] = mapped_column(Text, nullable=False)
    group: Mapped[str] = mapped_column("grp", String(16), nullable=False)  # calibration | test
    run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("evaluation_run.id", ondelete="SET NULL"),
                                                     nullable=True)
    run_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    ran_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expert_recommendation: Mapped[str | None] = mapped_column(String(16), nullable=True)
    expert_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    expert_blind: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    expert_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    expert_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    pilot: Mapped[Pilot] = relationship(back_populates="cases")
    asset: Mapped[Asset] = relationship()
    run: Mapped["EvaluationRun | None"] = relationship()


class AppMarker(Base):
    """A one-off operation already applied, keyed by name (e.g. the demo reset token), so a
    container restart does not repeat it."""

    __tablename__ = "app_marker"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(200), nullable=False)
    set_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


# -- IP check (T39): one case per opportunity --------------------------------------
class IpCase(Base):
    """The IP file behind one decision on an asset (acquire/licence, file, make/sell, price).

    ``activities`` (what is done, where, by whom, from when), planned ``disclosures`` and
    design-around ``variants`` are short lists kept on the case; every change is logged in
    ``ip_event`` and reopens only the conclusions that depend on it."""

    __tablename__ = "ip_case"
    __table_args__ = (Index("ix_ip_case_asset", "asset_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("asset.id", ondelete="CASCADE"), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    question: Mapped[str] = mapped_column(String(16), nullable=False)
    confidential: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    relevant_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    activities: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    disclosures: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    variants: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    decisions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)

    asset: Mapped[Asset] = relationship()
    versions: Mapped[list["IpVersion"]] = relationship(cascade="all, delete-orphan", order_by="IpVersion.seq")
    rights: Mapped[list["IpRight"]] = relationship(cascade="all, delete-orphan", order_by="IpRight.created_at")
    references: Mapped[list["IpReference"]] = relationship(cascade="all, delete-orphan",
                                                           order_by="IpReference.created_at")
    elements: Mapped[list["IpElement"]] = relationship(cascade="all, delete-orphan", order_by="IpElement.position")
    searches: Mapped[list["IpSearch"]] = relationship(cascade="all, delete-orphan", order_by="IpSearch.run_on")
    findings: Mapped[list["IpFinding"]] = relationship(cascade="all, delete-orphan",
                                                       order_by="IpFinding.created_at")
    scenarios: Mapped[list["IpScenario"]] = relationship(cascade="all, delete-orphan",
                                                         order_by="IpScenario.created_at")
    candidates: Mapped[list["IpCandidate"]] = relationship(cascade="all, delete-orphan",
                                                           order_by="IpCandidate.rank")
    events: Mapped[list["IpEvent"]] = relationship(cascade="all, delete-orphan", order_by="IpEvent.at")


class IpVersion(Base):
    """A product (or invention) version: the text every comparison quotes. Never edited —
    a change is a new version. ``confirmed_by`` = the technical lead."""

    __tablename__ = "ip_version"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_case.id", ondelete="CASCADE"), nullable=False,
                                               index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    label: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    confirmed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class IpRight(Base):
    """A right the opportunity needs: who is registered as holder, who can actually grant
    it, and what is granted (``terms``; an absent key = not known)."""

    __tablename__ = "ip_right"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_case.id", ondelete="CASCADE"), nullable=False,
                                               index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    holder: Mapped[str | None] = mapped_column(Text, nullable=True)
    grantor: Mapped[str | None] = mapped_column(Text, nullable=True)
    grant_document: Mapped[str | None] = mapped_column(Text, nullable=True)
    contributors: Mapped[str | None] = mapped_column(Text, nullable=True)
    terms: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class IpReference(Base):
    """A document compared with the product or the invention: our own title (purpose
    ``own``), a third party's title (``fto``) or prior art (``prior_art``). ``statuses`` =
    legal status per country with its source and the day it was checked."""

    __tablename__ = "ip_reference"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_case.id", ondelete="CASCADE"), nullable=False,
                                               index=True)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    family: Mapped[str | None] = mapped_column(String(64), nullable=True)
    published_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source: Mapped[str] = mapped_column(Text, nullable=False)
    statuses: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # publications of the same family: [{number, country, kind, published}] — where to look, not a status
    members: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class IpElement(Base):
    """One row of a comparison: a claim element (or invention feature) against the other
    text, with both quotes. ``result`` is what was proposed; without both quotes the
    judgement stays suspended (see ipcase.effective)."""

    __tablename__ = "ip_element"
    __table_args__ = (Index("ix_ip_element_chart", "case_id", "reference_id", "version_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_case.id", ondelete="CASCADE"), nullable=False)
    reference_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_reference.id", ondelete="CASCADE"),
                                                    nullable=False)
    version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_version.id", ondelete="CASCADE"), nullable=False)
    claim_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    depends_on: Mapped[int | None] = mapped_column(Integer, nullable=True)
    alt_group: Mapped[str | None] = mapped_column(String(16), nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    result: Mapped[str] = mapped_column(String(16), nullable=False)
    ref_quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    product_quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    numeric: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    counter: Mapped[str | None] = mapped_column(Text, nullable=True)
    origin: Mapped[str] = mapped_column(String(8), nullable=False)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    reviewed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    recheck: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class IpSearch(Base):
    """A search that was run: query, source, date, countries, what was excluded and which
    sources were unavailable — so its limits stay visible."""

    __tablename__ = "ip_search"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_case.id", ondelete="CASCADE"), nullable=False,
                                               index=True)
    version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_version.id", ondelete="CASCADE"), nullable=False)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    query: Mapped[str] = mapped_column(Text, nullable=False)
    run_on: Mapped[date] = mapped_column(Date, nullable=False)
    countries: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    results: Mapped[int | None] = mapped_column(Integer, nullable=True)
    exclusions: Mapped[str | None] = mapped_column(Text, nullable=True)
    unavailable: Mapped[str | None] = mapped_column(Text, nullable=True)
    # T40: a search run by the Engine — every query sent with its totals, and the limits it met
    auto: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    reviewed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    recorded_by: Mapped[str] = mapped_column(String(128), nullable=False)


class IpCandidate(Base):
    """A patent family an Engine search found, waiting for a person: added to the
    comparisons or excluded with a reason (T40)."""

    __tablename__ = "ip_candidate"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_case.id", ondelete="CASCADE"), nullable=False,
                                               index=True)
    search_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_search.id", ondelete="CASCADE"), nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    number: Mapped[str] = mapped_column(String(64), nullable=False)
    family: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    applicants: Mapped[str | None] = mapped_column(Text, nullable=True)
    abstract: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    members: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    why: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="proposed")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IpFinding(Base):
    """A point entered by a person: fact, interpretation or missing information, with what
    would change it and what it depends on (version / countries / rights)."""

    __tablename__ = "ip_finding"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_case.id", ondelete="CASCADE"), nullable=False,
                                               index=True)
    area: Mapped[str] = mapped_column(String(16), nullable=False)
    nature: Mapped[str] = mapped_column(String(16), nullable=False)
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str | None] = mapped_column(Text, nullable=True)
    would_change: Mapped[str | None] = mapped_column(Text, nullable=True)
    critical: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    depends: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    settled_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    settled_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reopened_why: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class IpScenario(Base):
    """A with/without-the-rights cash-flow scenario. ``basis`` fingerprints the version,
    activities and rights it was computed on: when they change it is marked to redo."""

    __tablename__ = "ip_scenario"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_case.id", ondelete="CASCADE"), nullable=False,
                                               index=True)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    inputs: Mapped[dict] = mapped_column(JSONB, nullable=False)
    assumptions: Mapped[str] = mapped_column(Text, nullable=False)
    basis: Mapped[str] = mapped_column(String(64), nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class IpEvent(Base):
    """The case history: every change, review, reopening and decision."""

    __tablename__ = "ip_event"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ip_case.id", ondelete="CASCADE"), nullable=False,
                                               index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    by: Mapped[str] = mapped_column(String(128), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)


class ScreeningRecord(Base):
    """One EU project in the bulk screening (T41): CORDIS facts, the Engine's Result Card and
    a person's triage. Organisation level only. A reload never touches what people wrote."""

    __tablename__ = "screening_record"
    __table_args__ = (Index("ix_screening_record_triage", "triage"), Index("ix_screening_record_end", "end_date"))

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    project_id: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    programme: Mapped[str] = mapped_column(String(16), nullable=False)
    # health | other (medical by field of science) | cross (another part of the programme, T43)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    cluster: Mapped[str] = mapped_column(String(8), nullable=False, default="", server_default="")
    health_link: Mapped[str] = mapped_column(String(16), nullable=False, default="none", server_default="none")  # project | possible | none
    acronym: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    title: Mapped[str] = mapped_column(Text, nullable=False)
    objective: Mapped[str] = mapped_column(Text, nullable=False, default="")
    topic: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    topic_title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    scheme: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    fields: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    partners: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    countries: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    outputs: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    set_aside: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    summary_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # looked for, found or not
    card: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    result_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    clinical_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    loaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    # pages on the EU's result platforms (T42): links, dates and the Commission's mark, never the partners' texts
    listings: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    listings_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # a person's triage
    triage: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    route: Mapped[str | None] = mapped_column(String(32), nullable=True)
    next_action: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    link: Mapped[str | None] = mapped_column(Text, nullable=True)
    person_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    person_level: Mapped[int | None] = mapped_column(Integer, nullable=True)
    engine_at_review: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    audit_batch: Mapped[str | None] = mapped_column(String(16), nullable=True)
    history: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    asset_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("asset.id", ondelete="SET NULL"), nullable=True)

    results: Mapped[list["ScreeningResult"]] = relationship(back_populates="record", cascade="all, delete-orphan",
                                                            passive_deletes=True, order_by="ScreeningResult.position")


class ScreeningResult(Base):
    """One candidate result of a screened project (T43): the exact text it comes from and a person's
    answer. Redrawn whenever the project's texts change; what a person touched is never removed."""

    __tablename__ = "screening_result"
    __table_args__ = (UniqueConstraint("record_id", "key", name="uq_screening_result_key"),
                      Index("ix_screening_result_kind", "kind"), Index("ix_screening_result_verdict", "verdict"))

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    record_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("screening_record.id", ondelete="CASCADE"), nullable=False)
    key: Mapped[str] = mapped_column(String(32), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source: Mapped[str] = mapped_column(String(16), nullable=False)  # output | summary | person
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    quote: Mapped[str] = mapped_column(Text, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    also: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)  # other versions of the same thing
    maturity: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)  # false: no longer in the texts, kept for a person's work
    sample: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # a person's answer
    verdict: Mapped[str | None] = mapped_column(String(8), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    name: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    record: Mapped[ScreeningRecord] = relationship(back_populates="results")


class ScreeningLoad(Base):
    """One load of the CORDIS exports: when, by whom, and what was read, repaired or unreadable."""

    __tablename__ = "screening_load"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    by: Mapped[str] = mapped_column(String(128), nullable=False)
    counts: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
