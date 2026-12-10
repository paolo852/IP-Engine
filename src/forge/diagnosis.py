"""Dormancy DIAGNOSIS — why is this asset sleeping? (the "doctor", L4).

Dormancy rules say WHETHER an asset is dormant; this module says WHY. Following
the Forge kick-off (2026-12-09, M. Granieri): "there should be a reason for a
technology to be sleeping … the AI should analyse the portfolio and derive the
high-level reasons why it is not happening … give the medicine depending on the
disease, not one single remedy." Pushing an asset to market with an unresolved
barrier is pointless, so the diagnosis comes BEFORE the therapy (the route).

Each known barrier is checked DETERMINISTICALLY against signals the engine has
already stored and grounded — asset fields, the score, stream evidence, the
inventor's TRL answer, company validations — and reported as:

  * ``indicated`` — the stored evidence points to this barrier (with pointers);
  * ``clear``     — the evidence points away from it;
  * ``unknown``   — no data yet; the finding carries the QUESTION that resolves it.

Non-negotiables: nothing is guessed (rule 1 — every indicated finding carries its
evidence pointers; missing data is ``unknown``, never a default); thresholds and
remedies are config (rule 3); a diagnosis is a hypothesis for humans to confirm
(rule 4); TRL is never estimated — only the inventor's own band is read (rule 5);
the remedy is a suggestion, the committee decides.
"""

from __future__ import annotations

import enum
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import DiagnosisConfig, DormancyConfig, TrlConfig
from .db.models import Asset, AssetType
from .dormancy import (
    PATENT_AGE_DATE_KEYS,
    _clear_values,
    _first_date,
    _years_between,
)


class Finding(str, enum.Enum):
    indicated = "indicated"
    clear = "clear"
    unknown = "unknown"


@dataclass
class BarrierFinding:
    barrier: str  # config id, e.g. "residual_life"
    label: str
    status: Finding
    detail: str
    evidence: list[str] = field(default_factory=list)  # pointers (rule 1)
    remedy: str | None = None  # only when indicated — a suggestion
    question: str | None = None  # only when unknown — what humans must answer


@dataclass
class Diagnosis:
    asset_id: uuid.UUID | None
    title: str | None
    as_of: date
    findings: list[BarrierFinding] = field(default_factory=list)

    def with_status(self, status: Finding) -> list[BarrierFinding]:
        return [f for f in self.findings if f.status is status]

    @property
    def indicated(self) -> list[BarrierFinding]:
        return self.with_status(Finding.indicated)

    @property
    def unknown(self) -> list[BarrierFinding]:
        return self.with_status(Finding.unknown)

    @property
    def primary(self) -> BarrierFinding | None:
        """The first indicated barrier in config order — the leading hypothesis."""
        return self.indicated[0] if self.indicated else None

    def summary(self) -> str:
        if self.indicated:
            names = ", ".join(f.label[:1].lower() + f.label[1:] for f in self.indicated)
            head = f"Likely held back by: {names}."
        else:
            head = "No barrier indicated by the available signals."
        if self.unknown:
            head += f" {len(self.unknown)} barrier(s) unknown — data needed before ruling them out."
        return head + " (Diagnosis hypothesis — humans confirm.)"


@dataclass
class DiagnosisInputs:
    """Everything the diagnosis reads — all already stored and grounded."""

    asset: Asset
    score_dimensions: list[dict] | None = None  # AssetScore.dimensions
    evidence: list[Any] = field(default_factory=list)  # Evidence rows (stream, snippet)
    trl_band: str | None = None  # the inventor's own band, if given (rule 5)
    trl_recorded_at: Any = None
    need_outcomes: list[str] = field(default_factory=list)  # latest validation outcomes


# -- individual barrier checks ---------------------------------------------
def _residual_life(inp: DiagnosisInputs, cfg: DiagnosisConfig, as_of: date) -> BarrierFinding | None:
    if inp.asset.asset_type is not AssetType.patent:
        return None  # not applicable to non-patent assets
    # Term runs from filing; fall back through priority/grant/publication dates.
    start, key = _first_date(inp.asset.key_dates, PATENT_AGE_DATE_KEYS)
    if start is None:
        return _unknown(
            "residual_life", cfg,
            "no filing/priority date stored",
            "What is the filing (or priority) date? Residual protected life decides whether the investment can be recovered.",
        )
    remaining = cfg.patent_term_years - _years_between(start, as_of)
    ev = [f"asset.key_dates.{key}={start.isoformat()}"]
    if remaining < cfg.min_residual_life_years:
        return _indicated(
            "residual_life", cfg,
            f"~{max(remaining, 0):.1f} years of protection left (< {cfg.min_residual_life_years:g}) — "
            "too little time to recover a development investment",
            ev,
        )
    return _clear("residual_life", cfg, f"~{remaining:.1f} years of protection left", ev)


def _low_maturity(inp: DiagnosisInputs, cfg: DiagnosisConfig, trl_cfg: TrlConfig) -> BarrierFinding:
    if not inp.trl_band:
        return _unknown(
            "low_maturity", cfg,
            "the inventor has not given a TRL band — the Engine never estimates TRL (rule 5)",
            "Ask the inventor the TRL micro-check (forge trl-form).",
        )
    ev = [f"inventor_trl_check.trl_band={inp.trl_band}"]
    if trl_cfg.is_high(inp.trl_band):
        return _clear("low_maturity", cfg, f"inventor reports TRL {inp.trl_band} (high)", ev)
    return _indicated("low_maturity", cfg, f"inventor reports TRL {inp.trl_band} (low)", ev)


def _weak_market_pull(inp: DiagnosisInputs, cfg: DiagnosisConfig) -> BarrierFinding:
    dim = next((d for d in (inp.score_dimensions or []) if d.get("dimension") == "market_pull"), None)
    if dim is None or dim.get("value") is None:
        return _unknown(
            "weak_market_pull", cfg,
            "no market-pull signal scored yet",
            "Run the cross-referencing streams (forge pipeline) — or sharpen the candidate markets if they return nothing.",
        )
    value = float(dim["value"])
    ev = [f"score.market_pull={value:.2f} ({dim.get('rationale', '')})"]
    if value < cfg.market_pull_floor:
        return _indicated(
            "weak_market_pull", cfg, f"market pull {value:.2f} below the {cfg.market_pull_floor:g} floor", ev
        )
    return _clear("weak_market_pull", cfg, f"market pull {value:.2f}", ev)


def _no_validated_demand(inp: DiagnosisInputs, cfg: DiagnosisConfig) -> BarrierFinding:
    if not inp.need_outcomes:
        return _unknown(
            "no_validated_demand", cfg,
            "no company has been asked yet",
            "Test the need hypotheses with the companies (related firms first) and record the outcome.",
        )
    counts = Counter(inp.need_outcomes)
    ev = [f"need_validation: {n}× {o}" for o, n in sorted(counts.items())]
    if counts.get("need_confirmed"):
        return _clear("no_validated_demand", cfg, f"{counts['need_confirmed']} company(ies) confirmed a need", ev)
    return _indicated(
        "no_validated_demand", cfg,
        f"{len(inp.need_outcomes)} company response(s), none confirmed a need", ev,
    )


def _regulatory_barrier(inp: DiagnosisInputs, cfg: DiagnosisConfig) -> BarrierFinding:
    s3 = [e for e in inp.evidence if getattr(e, "stream", None) == "S3_roadmaps"]
    regs = [e for e in s3 if (e.snippet or "").startswith("regulation:")]
    if regs:
        return _indicated(
            "regulatory_barrier", cfg,
            f"{len(regs)} named regulation(s) govern the problem space — verify the compliance burden",
            [f"[S3_roadmaps] {e.snippet}" for e in regs],
        )
    if not s3:
        return _unknown(
            "regulatory_barrier", cfg,
            "no roadmap/regulation evidence retrieved",
            "Is the target market regulated (certification, approval)? Check S3 coverage for this application.",
        )
    return _clear("regulatory_barrier", cfg, "no named regulation in the retrieved problem-space documents",
                  [f"[S3_roadmaps] {s3[0].snippet}"])


def _ipc_subclass(code: str) -> str:
    return re.sub(r"\s+", "", code or "").upper()[:4]


def _capital_intensity(inp: DiagnosisInputs, cfg: DiagnosisConfig) -> BarrierFinding:
    codes = list(inp.asset.classification_codes or [])
    if not codes:
        return _unknown(
            "capital_intensity", cfg,
            "no classification codes stored for the asset",
            "Which industry would have to build it, and with what capex? (IPC codes would let the Engine check.)",
        )
    hits = sorted({_ipc_subclass(c) for c in codes} & set(cfg.capital_intensive_ipc))
    ev = [f"asset.classification_codes={', '.join(codes)}"]
    if hits:
        return _indicated(
            "capital_intensity", cfg, f"IPC {', '.join(hits)} — typically capital-intensive to bring to market", ev
        )
    return _clear("capital_intensity", cfg, "no capital-intensive IPC class among the asset's codes", ev)


def _fragmented_ownership(inp: DiagnosisInputs, cfg: DiagnosisConfig) -> BarrierFinding:
    owners = list(inp.asset.owners or []) + list(inp.asset.co_owners or [])
    if not owners:
        return _unknown(
            "fragmented_ownership", cfg, "no owners recorded", "Who owns the asset, and in what shares?"
        )
    ev = [f"asset.owners={inp.asset.owners or []}"] + (
        [f"asset.co_owners={inp.asset.co_owners}"] if inp.asset.co_owners else []
    )
    if len(set(owners)) > 1:
        return _indicated(
            "fragmented_ownership", cfg,
            f"{len(set(owners))} owners — every exploitation deal needs all of them to agree", ev,
        )
    return _clear("fragmented_ownership", cfg, "single owner", ev)


def _encumbrance(inp: DiagnosisInputs, cfg: DiagnosisConfig, dormancy_cfg: DormancyConfig) -> BarrierFinding:
    value = inp.asset.encumbrances
    if value is None:
        return _unknown(
            "encumbrance", cfg, "encumbrance status not recorded",
            "Is there any licence, option or spin-off on this asset?",
        )
    ev = [f"asset.encumbrances='{value}'"]
    if value.strip().lower() in _clear_values(dormancy_cfg.signals):
        return _clear("encumbrance", cfg, "no encumbrance recorded", ev)
    return _indicated("encumbrance", cfg, f"recorded encumbrance: {value}", ev)


def _team_engagement(inp: DiagnosisInputs, cfg: DiagnosisConfig) -> BarrierFinding:
    if inp.trl_band:
        when = getattr(inp.trl_recorded_at, "date", lambda: None)()
        return _clear(
            "team_engagement", cfg,
            "the inventor responded to the TRL micro-check" + (f" ({when.isoformat()})" if when else ""),
            [f"inventor_trl_check.trl_band={inp.trl_band}"],
        )
    return _unknown(
        "team_engagement", cfg,
        "no response from the inventor yet",
        "Is the inventor (or a team) available and motivated to take this forward?",
    )


# -- finding constructors ----------------------------------------------------
def _label(bid: str, cfg: DiagnosisConfig) -> str:
    return cfg.barriers.get(bid, {}).get("label", bid)


def _indicated(bid, cfg, detail, evidence) -> BarrierFinding:
    return BarrierFinding(bid, _label(bid, cfg), Finding.indicated, detail, list(evidence),
                          remedy=cfg.barriers.get(bid, {}).get("remedy"))


def _clear(bid, cfg, detail, evidence=()) -> BarrierFinding:
    return BarrierFinding(bid, _label(bid, cfg), Finding.clear, detail, list(evidence))


def _unknown(bid, cfg, detail, question) -> BarrierFinding:
    return BarrierFinding(bid, _label(bid, cfg), Finding.unknown, detail, [], question=question)


# -- the diagnosis -----------------------------------------------------------
def diagnose(
    inp: DiagnosisInputs,
    *,
    cfg: DiagnosisConfig,
    trl_cfg: TrlConfig,
    dormancy_cfg: DormancyConfig,
    as_of: date | None = None,
) -> Diagnosis:
    """Run every barrier check and return the findings in config order."""
    as_of = as_of or date.today()
    checks = {
        "residual_life": lambda: _residual_life(inp, cfg, as_of),
        "low_maturity": lambda: _low_maturity(inp, cfg, trl_cfg),
        "weak_market_pull": lambda: _weak_market_pull(inp, cfg),
        "no_validated_demand": lambda: _no_validated_demand(inp, cfg),
        "regulatory_barrier": lambda: _regulatory_barrier(inp, cfg),
        "capital_intensity": lambda: _capital_intensity(inp, cfg),
        "fragmented_ownership": lambda: _fragmented_ownership(inp, cfg),
        "encumbrance": lambda: _encumbrance(inp, cfg, dormancy_cfg),
        "team_engagement": lambda: _team_engagement(inp, cfg),
    }
    diag = Diagnosis(asset_id=inp.asset.id, title=inp.asset.title, as_of=as_of)
    for bid in cfg.barriers:  # config order = display + priority order
        finding = checks[bid]()
        if finding is not None:
            diag.findings.append(finding)
    return diag


def gather_inputs(session: Session, asset: Asset) -> DiagnosisInputs:
    """Read the stored signals the diagnosis needs for one asset."""
    from sqlalchemy import select as _select

    from .db.models import NeedValidation
    from .repository import get_evidence, get_score
    from .validation import latest_trl_check

    score = get_score(session, asset.id)
    trl = latest_trl_check(session, asset.id)
    # Latest validation outcome per (company, track) — same rule routing uses.
    seen: set = set()
    outcomes: list[str] = []
    rows = session.execute(
        _select(NeedValidation)
        .where(NeedValidation.asset_id == asset.id)
        .order_by(NeedValidation.recorded_at.desc())
    ).scalars()
    for v in rows:
        key = (v.company_id, v.track)
        if key not in seen:
            seen.add(key)
            outcomes.append(v.outcome.value)

    return DiagnosisInputs(
        asset=asset,
        score_dimensions=score.dimensions if score else None,
        evidence=get_evidence(session, asset.id),
        trl_band=trl.trl_band if trl else None,
        trl_recorded_at=trl.recorded_at if trl else None,
        need_outcomes=outcomes,
    )


def diagnose_asset(
    session: Session,
    asset: Asset,
    *,
    cfg: DiagnosisConfig,
    trl_cfg: TrlConfig,
    dormancy_cfg: DormancyConfig,
    as_of: date | None = None,
) -> Diagnosis:
    return diagnose(gather_inputs(session, asset), cfg=cfg, trl_cfg=trl_cfg,
                    dormancy_cfg=dormancy_cfg, as_of=as_of)


# -- portfolio macro-analysis ------------------------------------------------
@dataclass
class BarrierTally:
    barrier: str
    label: str
    indicated: int = 0
    unknown: int = 0
    clear: int = 0
    assets: list[str] = field(default_factory=list)  # titles where indicated


@dataclass
class PortfolioDiagnosis:
    asset_count: int
    tallies: list[BarrierTally]  # most-indicated first
    diagnoses: list[Diagnosis] = field(default_factory=list)


def portfolio_diagnosis(
    session: Session,
    *,
    cfg: DiagnosisConfig,
    trl_cfg: TrlConfig,
    dormancy_cfg: DormancyConfig,
    as_of: date | None = None,
) -> PortfolioDiagnosis:
    """Diagnose every asset and tally the barriers across the portfolio — which
    reasons dominate why IP stays dormant (kick-off: J. Pérez Rodríguez)."""
    tallies = {bid: BarrierTally(bid, spec["label"]) for bid, spec in cfg.barriers.items()}
    diagnoses: list[Diagnosis] = []
    from .db.models import AssetStage

    # New IP on the light track is not dormant stock — it is not diagnosed here.
    new_ip = set(session.execute(select(AssetStage.asset_id).where(AssetStage.track == "new_ip")).scalars())
    for asset in session.execute(select(Asset).order_by(Asset.created_at)).scalars():
        if asset.id in new_ip:
            continue
        d = diagnose_asset(session, asset, cfg=cfg, trl_cfg=trl_cfg, dormancy_cfg=dormancy_cfg, as_of=as_of)
        diagnoses.append(d)
        for f in d.findings:
            t = tallies[f.barrier]
            setattr(t, f.status.value, getattr(t, f.status.value) + 1)
            if f.status is Finding.indicated:
                t.assets.append(asset.title or str(asset.id))
    ordered = sorted(tallies.values(), key=lambda t: (-t.indicated, -t.unknown, t.barrier))
    return PortfolioDiagnosis(asset_count=len(diagnoses), tallies=ordered, diagnoses=diagnoses)
