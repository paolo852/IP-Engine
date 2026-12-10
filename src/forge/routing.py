"""Step 4 — the routing matrix (Excellence §1.2.4): readiness × vehicle.

"After the fit gate, the committee selects a path using two questions: what
evidence or development is needed before a transaction is justified, and whether
an existing or a new company is the appropriate route. Readiness is assessed
against the requirements of the application and prospective transaction, informed
by technical maturity but without a universal TRL threshold."

                          existing company          new company
    ready to transact     Licensing Sprint          Venture Sprint
    further development   Co-development Sprint     Maturation Sprint

plus direct TTO licensing (ready, existing company, no intensive sprint) and, when
no path is credible, park / watch / release.

The Engine PRE-FILLS the matrix — it never decides:
  * vehicle  <- the fit records: a confirming producer / licensee / start-up, or an
                adopter able to license, points to an existing company; a need
                confirmed only by customers/end users points to a new company;
  * readiness <- technical gaps reported by the adopters (any -> further
                development), then the inventor's OWN TRL band (rule 5 — never
                estimated). Without the band, readiness stays open.
It stays PENDING until the fit gate passes; with no confirmed need it suggests
park. Every suggestion carries its reasons; the committee picks the cell.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import TrlConfig
from .db.models import Asset, AssetRouting, NeedOutcome
from .fit import fit_gate, latest_fits, passes
from .validation import latest_trl_check

MATRIX: dict[tuple[str, str], str] = {
    ("existing", "ready"): "licensing_sprint",
    ("existing", "development"): "codevelopment_sprint",
    ("new", "ready"): "venture_sprint",
    ("new", "development"): "maturation_sprint",
}
SPRINT_PATHS = tuple(MATRIX.values())
EXECUTE_PATHS = SPRINT_PATHS + ("direct_licensing",)
PARK_PATHS = ("park", "watch", "release")
PATHS = EXECUTE_PATHS + PARK_PATHS

PATH_LABELS: dict[str, str] = {
    "licensing_sprint": "Licensing Sprint",
    "codevelopment_sprint": "Co-development Sprint",
    "venture_sprint": "Venture Sprint",
    "maturation_sprint": "Maturation Sprint",
    "direct_licensing": "Direct TTO licensing",
    "park": "Park",
    "watch": "Watch list",
    "release": "Release",
}
VEHICLE_LABELS = {"existing": "Existing company", "new": "New company"}
READINESS_LABELS = {"ready": "Ready to pursue a transaction", "development": "Further development required"}

# Roles on the supply side: an existing firm that could exploit the result.
_EXISTING_ROLES = {"producer", "licensee", "startup"}
_NO_GAP = {"", "none", "no", "-", "n/a", "na", "nessuna", "nessuno"}


@dataclass
class RoutingResult:
    status: str  # pending | ready
    vehicle: str | None
    readiness: str | None
    suggested_path: str | None
    rationale: str
    reasons: list[str] = field(default_factory=list)  # one line per input considered

    @property
    def label(self) -> str:
        return PATH_LABELS.get(self.suggested_path or "", "pending")


def _real_gap(text: str | None) -> bool:
    return bool(text) and text.strip().lower() not in _NO_GAP


def compute_routing(session: Session, asset_id: uuid.UUID, *, trl_cfg: TrlConfig) -> RoutingResult:
    """Pre-fill the matrix for one asset from the fit records and the inventor TRL."""
    fits = latest_fits(session, asset_id)
    gate = fit_gate(session, asset_id)

    if not fits:
        return RoutingResult("pending", None, None, None,
                             "Pending — the fit gate comes first: no adopter interview recorded yet.",
                             ["no fit record"])
    if not gate.ok:
        if not any(v.outcome is NeedOutcome.need_confirmed for v in fits):
            return RoutingResult(
                "ready", None, None, "park",
                "No named adopter confirmed the need — park with a documented, testable "
                "condition for reconsideration.",
                [f"{v.company.name}: {v.outcome.value}" for v in fits],
            )
        return RoutingResult("pending", None, None, None,
                             "Pending — a need was confirmed but the fit record is incomplete.",
                             gate.reasons)

    passing = [v for v in fits if passes(v)]
    reasons: list[str] = []

    supply = [v for v in passing if v.adopter_role in _EXISTING_ROLES or v.can_license]
    if supply:
        vehicle = "existing"
        reasons.append("vehicle → existing company: " + ", ".join(
            f"{v.company.name} ({v.adopter_role}{', can license' if v.can_license else ''})" for v in supply))
    else:
        vehicle = "new"
        reasons.append("vehicle → new company: the need was confirmed by "
                       + ", ".join(f"{v.company.name} ({v.adopter_role})" for v in passing)
                       + ", and no confirming firm is positioned to exploit it")

    gaps = [f"{v.company.name}: {v.technical_gaps}" for v in passing if _real_gap(v.technical_gaps)]
    trl = latest_trl_check(session, asset_id)
    if gaps:
        readiness = "development"
        reasons.append("readiness → further development: adopter-reported gaps — " + "; ".join(gaps))
    elif trl is None:
        return RoutingResult(
            "pending", vehicle, None, None,
            "Pending — readiness is open: no technical gap reported, but the inventor has not "
            "given a TRL band yet (the Engine never estimates TRL).",
            reasons + ["readiness: ask the inventor the TRL micro-check"],
        )
    elif trl_cfg.is_high(trl.trl_band):
        readiness = "ready"
        reasons.append(f"readiness → ready: no gaps reported; inventor TRL band {trl.trl_band}")
    else:
        readiness = "development"
        reasons.append(f"readiness → further development: inventor TRL band {trl.trl_band}")

    path = MATRIX[(vehicle, readiness)]
    return RoutingResult(
        "ready", vehicle, readiness, path,
        f"Suggested: {PATH_LABELS[path]} ({VEHICLE_LABELS[vehicle].lower()}, "
        f"{READINESS_LABELS[readiness].lower()}). A suggestion — the committee decides.",
        reasons,
    )


def save_routing(session: Session, asset: Asset, result: RoutingResult) -> AssetRouting:
    """Persist (upsert) the suggestion — one row per asset, recomputed in place."""
    row = session.execute(
        select(AssetRouting).where(AssetRouting.asset_id == asset.id)
    ).scalar_one_or_none()
    if row is None:
        row = AssetRouting(asset=asset)
        session.add(row)
    row.status = result.status
    row.vehicle = result.vehicle
    row.readiness = result.readiness
    row.suggested_path = result.suggested_path
    row.rationale = result.rationale
    session.commit()
    return row


def get_routing(session: Session, asset_id: uuid.UUID) -> AssetRouting | None:
    return session.execute(
        select(AssetRouting).where(AssetRouting.asset_id == asset_id)
    ).scalar_one_or_none()


def route_asset(session: Session, asset: Asset, *, trl_cfg: TrlConfig) -> AssetRouting:
    return save_routing(session, asset, compute_routing(session, asset.id, trl_cfg=trl_cfg))
