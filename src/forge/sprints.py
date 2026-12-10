"""Step 5 — Execute: sprints with dated gates (Excellence Table 1.2-4).

"Each path is run as a sprint, a short, time-boxed programme with one defined
output and gates at which the case can continue, change route or stop." Gates and
durations come from config/sprints.yaml. Stopping is allowed at every gate; there
is no rejection quota. A stop parks the asset with its reason; a change of route
sends it back to the committee.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .config import ConfigError, _read_yaml
from .db.models import Asset, Sprint, SprintGate


@dataclass(frozen=True)
class SprintSpec:
    path: str
    label: str
    duration_days: int
    lead_role: str
    output: str
    gates: tuple[tuple[int, str], ...]  # (day offset, name)


def load_sprints_config(path: str = "config/sprints.yaml") -> dict[str, SprintSpec]:
    data = _read_yaml(path).get("paths")
    if not isinstance(data, dict) or not data:
        raise ConfigError("sprints config needs a non-empty 'paths' mapping")
    out: dict[str, SprintSpec] = {}
    for key, spec in data.items():
        gates = spec.get("gates") or []
        if not gates:
            raise ConfigError(f"sprint {key!r} needs at least one gate")
        days = [int(g["day"]) for g in gates]
        if days != sorted(days):
            raise ConfigError(f"sprint {key!r} gates must be in day order")
        out[key] = SprintSpec(
            path=key,
            label=str(spec["label"]),
            duration_days=int(spec["duration_days"]),
            lead_role=str(spec.get("lead_role", "")),
            output=str(spec["output"]),
            gates=tuple((int(g["day"]), str(g["name"])) for g in gates),
        )
    return out


def start_sprint(
    session: Session,
    asset: Asset,
    *,
    path: str,
    lead: str,
    specs: dict[str, SprintSpec],
    started_on: date | None = None,
) -> Sprint:
    if path not in specs:
        raise ValueError(f"no sprint configured for path {path!r}")
    if not lead or not lead.strip():
        raise ValueError("the committee must name a sprint lead")
    spec = specs[path]
    start = started_on or date.today()
    sprint = Sprint(
        asset_id=asset.id,
        path=path,
        lead=lead.strip(),
        started_on=start,
        due_on=start + timedelta(days=spec.duration_days),
        status="running",
        expected_output=spec.output,
    )
    for i, (day, name) in enumerate(spec.gates):
        sprint.gates.append(
            SprintGate(seq=i, name=name, due_on=start + timedelta(days=day), status="pending")
        )
    session.add(sprint)
    session.commit()
    return sprint


def current_sprint(session: Session, asset_id: uuid.UUID) -> Sprint | None:
    stmt = (
        select(Sprint)
        .where(Sprint.asset_id == asset_id)
        .options(selectinload(Sprint.gates))
        .order_by(Sprint.started_on.desc(), Sprint.id.desc())
        .limit(1)
    )
    return session.execute(stmt).scalars().first()


def next_gate(sprint: Sprint) -> SprintGate | None:
    return next((g for g in sprint.gates if g.status == "pending"), None)


def _close_gate(gate: SprintGate, status: str, by: str, note: str | None) -> None:
    gate.status = status
    gate.decided_by = by
    gate.note = note
    gate.decided_at = datetime.now(timezone.utc)


def pass_gate(session: Session, sprint: Sprint, *, by: str, note: str | None = None,
              output: str | None = None, today: date | None = None) -> Sprint:
    """Pass the next pending gate. Passing the LAST gate completes the sprint and
    requires the output actually achieved (e.g. 'licence signed with X')."""
    gate = next_gate(sprint)
    if sprint.status != "running" or gate is None:
        raise ValueError("this sprint has no pending gate")
    is_last = gate.seq == max(g.seq for g in sprint.gates)
    if is_last and not (output and output.strip()):
        raise ValueError("passing the final gate requires the output achieved")
    _close_gate(gate, "passed", by, note)
    if is_last:
        sprint.status = "completed"
        sprint.output = output.strip()
        sprint.ended_on = today or date.today()
    session.commit()
    return sprint


def stop_sprint(session: Session, sprint: Sprint, *, by: str, note: str,
                reroute: bool = False, today: date | None = None) -> Sprint:
    """Stop at the current gate, or change route (back to the committee)."""
    if not note or not note.strip():
        raise ValueError("stopping or re-routing a sprint needs a reason")
    gate = next_gate(sprint)
    if sprint.status != "running" or gate is None:
        raise ValueError("this sprint is not running")
    status = "rerouted" if reroute else "stopped"
    _close_gate(gate, status, by, note)
    for g in sprint.gates:
        if g.status == "pending":
            g.status = "skipped"
    sprint.status = status
    sprint.ended_on = today or date.today()
    session.commit()
    return sprint
