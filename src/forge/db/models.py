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
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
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
        return self.licence in (Licence.licensed_dealroom, Licence.licensed_patstat)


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


class RoutingStatus(str, enum.Enum):
    """Whether both human validations exist yet for two-axis routing."""

    pending = "pending"  # awaiting a need validation and/or the inventor's TRL
    ready = "ready"


class NeedAxis(str, enum.Enum):
    """The resolved NEED axis (from need validations)."""

    customer = "customer"
    producer = "producer"
    none = "none"  # no confirmed need (denied / no-response)


class TrlAxis(str, enum.Enum):
    """The resolved TRL axis — a reading of the inventor's own band (rule 5)."""

    high = "high"  # ~6-9
    low = "low"  # ~2-4


class RouteType(str, enum.Enum):
    """The four-outcome routes the two axes cross into (a SUGGESTION only)."""

    venture = "venture"  # venture creation (sprint)
    licensing = "licensing"
    maturation = "maturation"  # needs-oriented maturation (signpost external funding)
    option = "option"  # option / co-development
    park = "park"  # logged, no route


class AssetRouting(Base):
    """The engine's two-axis routing SUGGESTION for an asset (brief §L4.4).

    Routing is NOT the score: it is the crossing of two HUMAN validations — the
    need axis (from the company) and the TRL axis (from the inventor). It stays
    ``pending`` until both records exist, then suggests one of four routes. The
    committee decides; both the suggestion and (optionally) the committee's
    decision are stored. One row per asset, recomputed in place.
    """

    __tablename__ = "asset_routing"
    __table_args__ = (UniqueConstraint("asset_id", name="uq_asset_routing_asset"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=_uuid)
    asset_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("asset.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[RoutingStatus] = mapped_column(
        Enum(RoutingStatus, name="routing_status"), nullable=False
    )
    need_axis: Mapped[NeedAxis | None] = mapped_column(
        Enum(NeedAxis, name="need_axis"), nullable=True
    )
    trl_axis: Mapped[TrlAxis | None] = mapped_column(
        Enum(TrlAxis, name="trl_axis"), nullable=True
    )
    suggested_route: Mapped[RouteType | None] = mapped_column(
        Enum(RouteType, name="route_type"), nullable=True
    )
    committee_decision: Mapped[str | None] = mapped_column(String(32), nullable=True)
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
