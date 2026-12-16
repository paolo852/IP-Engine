"""Renewal decisions (Excellence §1.2.5, "At renewal").

Every patent renewal deadline becomes an EXPLICIT decision — renew, renew narrowed,
let lapse, or release (with the university's approval) — taken by people and
informed by the latest market evidence the Engine has: where the asset is in the
five-step flow, whether an adopter confirmed a need, the suggested path, the
leading reason for inactivity, the residual protected life and the score. The
Engine suggests with stated reasons; it never decides. "Savings will be
attributed only to documented release decisions."
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import ConfigError, _read_yaml
from .db.models import Asset, AssetType, RenewalDecision
from .dormancy import _first_date

DECISIONS: dict[str, str] = {
    "renew": "Renew",
    "renew_narrowed": "Renew, narrowed (fewer countries or claims)",
    "let_lapse": "Let it lapse",
    "release": "Release (needs the university's approval)",
}


@dataclass(frozen=True)
class RenewalConfig:
    first_renewal_year: int
    max_term_years: int
    window_days: int
    expand_within_days: int = 30


def load_renewal_config(path: str = "config/renewal.yaml") -> RenewalConfig:
    data = _read_yaml(path)
    try:
        cfg = RenewalConfig(
            first_renewal_year=int(data.get("first_renewal_year", 3)),
            max_term_years=int(data.get("max_term_years", 20)),
            window_days=int(data.get("window_days", 90)),
            expand_within_days=int(data.get("expand_within_days", 30)),
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"renewal config values must be integers: {exc}") from exc
    if not 1 <= cfg.first_renewal_year < cfg.max_term_years:
        raise ConfigError("renewal 'first_renewal_year' must be between 1 and max_term_years")
    if not 0 <= cfg.expand_within_days <= cfg.window_days:
        raise ConfigError("renewal 'expand_within_days' must be between 0 and window_days")
    return cfg


def _anniversary(start: date, years: int) -> date:
    try:
        return start.replace(year=start.year + years)
    except ValueError:  # 29 February
        return start.replace(year=start.year + years, day=28)


def _filing_date(asset: Asset) -> date | None:
    start, _ = _first_date(asset.key_dates, ("filing_date", "priority_date"))
    return start


def next_due(asset: Asset, *, today: date, cfg: RenewalConfig) -> date | None:
    """The next renewal deadline on/after ``today`` (None if not a live patent)."""
    if asset.asset_type is not AssetType.patent:
        return None
    status = f"{asset.fee_status or ''} {asset.legal_status or ''}".lower()
    if "lapsed" in status or "expired" in status:
        return None
    filing = _filing_date(asset)
    if filing is None:
        return None
    for n in range(cfg.first_renewal_year - 1, cfg.max_term_years):
        due = _anniversary(filing, n)
        if due >= today:
            return due
    return None


def decision_for(session: Session, asset_id: uuid.UUID, due_on: date) -> RenewalDecision | None:
    return session.execute(
        select(RenewalDecision).where(RenewalDecision.asset_id == asset_id, RenewalDecision.due_on == due_on)
    ).scalar_one_or_none()


def renewals_due(session: Session, *, today: date, cfg: RenewalConfig) -> list[tuple[Asset, date]]:
    """Live patents whose next deadline falls within the window and is undecided."""
    out = []
    for asset in session.execute(select(Asset).where(Asset.asset_type == AssetType.patent)).scalars():
        due = next_due(asset, today=today, cfg=cfg)
        if due is not None and (due - today).days <= cfg.window_days and decision_for(session, asset.id, due) is None:
            out.append((asset, due))
    return sorted(out, key=lambda x: x[1])


@dataclass
class RenewalBrief:
    due_on: date | None
    years_left: float | None
    suggestion: str | None
    reasons: list[str] = field(default_factory=list)
    evidence: dict = field(default_factory=dict)


def renewal_brief(session: Session, asset: Asset, *, today: date, cfg: RenewalConfig,
                  trl_cfg, diagnosis_cfgs: dict) -> RenewalBrief:
    """The latest market evidence for the renewal decision, and a suggestion."""
    from .diagnosis import diagnose_asset
    from .fit import fit_gate
    from .repository import get_score
    from .routing import PATH_LABELS, compute_routing
    from .workflow import STAGE_LABELS, get_stage

    due = next_due(asset, today=today, cfg=cfg)
    filing = _filing_date(asset)
    years_left = (_anniversary(filing, cfg.max_term_years) - today).days / 365.25 if filing else None
    stage = get_stage(session, asset.id)
    gate = fit_gate(session, asset.id)
    routing = compute_routing(session, asset.id, trl_cfg=trl_cfg)
    diagnosis = diagnose_asset(session, asset, **diagnosis_cfgs)
    score = get_score(session, asset.id)
    min_life = diagnosis_cfgs["cfg"].min_residual_life_years

    reasons = [f"stage: {STAGE_LABELS[stage]}"]
    reasons.append("fit gate passed — a named adopter confirmed the need" if gate.ok
                   else "no adopter-confirmed need yet")
    if routing.suggested_path:
        reasons.append(f"suggested path: {PATH_LABELS[routing.suggested_path]}")
    if diagnosis.primary:
        reasons.append(f"leading reason for inactivity: {diagnosis.primary.label.lower()}")
    if years_left is not None:
        reasons.append(f"~{years_left:.1f} years of protection left")

    if stage in ("execute", "done") or gate.ok:
        suggestion = "renew"
        reasons.insert(0, "a validated need or a running sprint depends on these rights")
    elif stage in ("released", "excluded"):
        suggestion = "let_lapse"
        reasons.insert(0, "the asset left the pipeline")
    elif stage in ("parked", "watch"):
        if years_left is not None and years_left < min_life:
            suggestion = "let_lapse"
            reasons.insert(0, "parked with no confirmed need and a short residual life")
        else:
            suggestion = "renew_narrowed"
            reasons.insert(0, "parked: keep only the core claims/countries while the reopening condition is pending")
    elif stage == "screen":
        suggestion = None
        reasons.insert(0, "not screened yet — screen it before the deadline")
    else:
        suggestion = "renew"
        reasons.insert(0, "still being assessed — keep the option open until the fit gate")

    evidence = {
        "stage": stage,
        "fit_gate_passed": gate.ok,
        "suggested_path": routing.suggested_path,
        "leading_reason": diagnosis.primary.barrier if diagnosis.primary else None,
        "years_left": round(years_left, 1) if years_left is not None else None,
        "score": score.ventureability if score else None,
        "coverage": score.coverage if score else None,
    }
    return RenewalBrief(due, years_left, suggestion, reasons, evidence)


def decide_renewal(session: Session, asset: Asset, *, due_on: date, decision: str, decided_by: str,
                   brief: RenewalBrief, rationale: str | None = None,
                   approved_by: str | None = None) -> RenewalDecision:
    from .workflow import GateError, park

    if decision not in DECISIONS:
        raise ValueError(f"decision must be one of {list(DECISIONS)}")
    if decision in ("let_lapse", "release") and not (rationale and rationale.strip()):
        raise GateError("letting a patent lapse or releasing it needs a documented rationale")
    if decision == "release" and not (approved_by and approved_by.strip()):
        raise GateError("release requires the university's approval (approved by)")
    if decision_for(session, asset.id, due_on) is not None:
        raise GateError(f"a decision for the {due_on.isoformat()} deadline is already recorded")
    row = RenewalDecision(
        asset_id=asset.id, due_on=due_on, decision=decision, rationale=(rationale or "").strip() or None,
        engine_suggestion=brief.suggestion, evidence=brief.evidence, approved_by=approved_by,
        decided_by=decided_by,
    )
    session.add(row)
    session.commit()
    if decision == "release":
        park(session, asset, kind="release", reason=f"released at renewal: {rationale}",
             created_by=decided_by, approved_by=approved_by)
    return row
