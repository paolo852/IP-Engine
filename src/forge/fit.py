"""Step 3 — Validate: the fit record and the FIT GATE (Excellence §1.2.3).

"A T2M operator or trained TTO practitioner will speak directly with a named
representative of a potential adopter. A fit record must establish the problem,
the current alternative, its operational or economic consequence, the performance
required, the relevant decision-maker and the company's likely role … It must also
explain why the asset could plausibly contribute and which technical gaps remain.
A dated interview record and company-confirmed summary will support the
committee's decision. General expressions of interest, patent citations and
AI-generated needs are insufficient."

So the fit gate passes only on a COMPLETE, DATED, COMPANY-CONFIRMED record of a
confirmed need from a named adopter. Anything less is shown with exactly what is
missing. Passing the gate establishes a justified commercial hypothesis — not
willingness to pay or technical suitability, which later steps still test.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .db.models import Asset, NeedOutcome, NeedValidation, Track

# Adopter roles, and which side of the market each one is on.
ADOPTER_ROLES: dict[str, Track] = {
    "customer": Track.customer,   # experiences the problem
    "end_user": Track.customer,   # incl. public end users (hospitals, utilities)
    "producer": Track.producer,   # could make / sell the solution
    "licensee": Track.producer,
    "startup": Track.producer,
}

# Fields the interview must establish before the gate can pass (labels for the UI).
REQUIRED_FIELDS: dict[str, str] = {
    "problem": "the problem they need to solve",
    "current_alternative": "the current alternative",
    "consequence": "its operational or economic consequence",
    "performance_required": "the performance an alternative must deliver",
    "decision_maker": "the relevant decision-maker",
    "why_asset_fits": "why the asset could plausibly contribute",
}


@dataclass
class Gate:
    ok: bool
    reasons: list[str] = field(default_factory=list)  # what is missing, in plain words


def record_fit(
    session: Session,
    asset: Asset,
    *,
    company_id: uuid.UUID,
    adopter_role: str,
    outcome: NeedOutcome,
    validated_by: str,
    interview_date: date | None = None,
    interviewee_role: str | None = None,
    problem: str | None = None,
    current_alternative: str | None = None,
    consequence: str | None = None,
    performance_required: str | None = None,
    decision_maker: str | None = None,
    why_asset_fits: str | None = None,
    technical_gaps: str | None = None,
    company_confirmed: bool = False,
    can_trial: bool | None = None,
    can_buy: bool | None = None,
    can_license: bool | None = None,
    note: str | None = None,
) -> NeedValidation:
    """Record one adopter interview as a fit record (append-only; latest counts)."""
    if adopter_role not in ADOPTER_ROLES:
        raise ValueError(f"adopter_role must be one of {sorted(ADOPTER_ROLES)}")

    def clean(v):
        return v.strip() if isinstance(v, str) and v.strip() else None

    row = NeedValidation(
        asset=asset,
        company_id=company_id,
        track=ADOPTER_ROLES[adopter_role],
        outcome=outcome,
        validated_by=validated_by,
        note=clean(note),
        adopter_role=adopter_role,
        interviewee_role=clean(interviewee_role),
        interview_date=interview_date,
        problem=clean(problem),
        current_alternative=clean(current_alternative),
        consequence=clean(consequence),
        performance_required=clean(performance_required),
        decision_maker=clean(decision_maker),
        why_asset_fits=clean(why_asset_fits),
        technical_gaps=clean(technical_gaps),
        company_confirmed=bool(company_confirmed),
        can_trial=can_trial,
        can_buy=can_buy,
        can_license=can_license,
    )
    session.add(row)
    session.commit()
    return row


def missing_for_gate(v: NeedValidation) -> list[str]:
    """What this record still lacks to pass the fit gate (empty = passes)."""
    if v.outcome is not NeedOutcome.need_confirmed:
        # The record's completeness is moot if the company did not confirm a need.
        return ["need denied" if v.outcome is NeedOutcome.need_denied else "no response yet"]
    missing: list[str] = []
    if v.interview_date is None:
        missing.append("no dated interview")
    for name, label in REQUIRED_FIELDS.items():
        if not getattr(v, name):
            missing.append(f"missing: {label}")
    if not v.company_confirmed:
        missing.append("summary not yet confirmed by the company")
    return missing


def passes(v: NeedValidation) -> bool:
    return not missing_for_gate(v)


def latest_fits(session: Session, asset_id: uuid.UUID) -> list[NeedValidation]:
    """Latest record per (company, side), newest first, with the company loaded."""
    stmt = (
        select(NeedValidation)
        .where(NeedValidation.asset_id == asset_id)
        .options(selectinload(NeedValidation.company))
        .order_by(NeedValidation.recorded_at.desc())
    )
    seen: set = set()
    out: list[NeedValidation] = []
    for v in session.execute(stmt).scalars():
        key = (v.company_id, v.track)
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


def fit_gate(session: Session, asset_id: uuid.UUID) -> Gate:
    """The fit gate: at least one named adopter's complete, company-confirmed fit."""
    fits = latest_fits(session, asset_id)
    if not fits:
        return Gate(False, ["no adopter interview recorded yet"])
    if any(passes(v) for v in fits):
        return Gate(True, [])
    reasons = []
    for v in fits:
        name = v.company.name if v.company else str(v.company_id)
        reasons.append(f"{name}: " + "; ".join(missing_for_gate(v)))
    return Gate(False, reasons)
