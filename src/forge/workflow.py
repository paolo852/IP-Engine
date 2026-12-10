"""The FORGE five-step flow as an explicit, gated state machine (Excellence §1.2).

    1 Screen -> 2 Map adopters -> 3 Validate (fit gate) -> 4 Decide -> 5 Execute -> done
                                       \\-> park / watch / release (with a condition)

"Spend little on many assets and much on few": each step has a gate the asset must
pass before the next, costlier step. People move assets; the code only refuses a
move whose gate is not met, and says exactly what is missing. Every move is logged
(StageEvent) — the decision log the "Learn" step reads.

Gates (from the method):
  * Screen -> Map adopters: the TTO confirmed the asset is genuinely stalled, the
    rights are clear (an unresolved co-ownership question goes to the rights
    holders BEFORE outreach) and named who holds the know-how. The reason for
    inactivity is confirmed, corrected or left open ("an unknown reason stays open
    until checked").
  * Map adopters -> Validate: at least one named adopter to approach.
  * Validate -> Decide: the FIT GATE — a complete, dated, company-confirmed fit
    record from a named adopter (forge.fit).
  * Decide -> Execute: the committee chose a path and named the lead.
  * Execute -> done: the sprint's final gate passed with its output recorded.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db.models import (
    Asset,
    AssetStage,
    CommitteeDecision,
    DecisionType,
    ParkRecord,
    ScreeningCheck,
    StageEvent,
)
from .fit import Gate, fit_gate

FLOW = ("screen", "map_adopters", "validate", "decide", "execute", "done")
# New IP (Excellence §1.2.5): a day-zero brief takes the place of steps 1-2, then
# the asset shares validation, the committee and the sprints with the stock.
LIGHT_FLOW = ("brief", "validate", "decide", "execute", "done")
OFF_FLOW = ("parked", "watch", "released", "excluded")
STAGES = FLOW + ("brief",) + OFF_FLOW

TRIGGERS = {
    "disclosure": "At disclosure — before the filing decision",
    "doctoral": "Doctoral result — before the candidate leaves",
    "project_end": "Project in its final year — before the consortium dissolves",
}
FILING_DECISIONS = {
    "file": "File",
    "file_narrow": "File narrowly (fewer countries or claims)",
    "defer": "Defer (more evidence first)",
    "do_not_file": "Do not file",
}

STAGE_LABELS = {
    "screen": "1 · Screen",
    "map_adopters": "2 · Map adopters",
    "validate": "3 · Validate",
    "decide": "4 · Decide",
    "execute": "5 · Execute",
    "brief": "Day-zero brief",
    "done": "Done",
    "parked": "Parked",
    "watch": "Watch list",
    "released": "Released",
    "excluded": "Not dormant",
}
STAGE_OWNERS = {
    "brief": "T2M Unit + TTO",
    "screen": "T2M Unit + TTO",
    "map_adopters": "T2M Fellows",
    "validate": "T2M Fellows & practitioners",
    "decide": "Deal-flow committee",
    "execute": "Sprint lead",
}

DORMANCY_STATUSES = {
    "stalled": "Genuinely stalled opportunity",
    "active_development": "Active development (not dormant)",
    "incomplete_record": "Incomplete record — fix before screening",
    "non_commercial": "Deliberately non-commercial output",
}
RIGHTS_STATUSES = {
    "clear": "Rights clear",
    "co_ownership_unresolved": "Co-ownership unresolved",
    "restricted": "Restricted (existing agreement)",
    "unknown": "Not yet checked",
}
REASON_SOURCES = ("engine_confirmed", "corrected", "unknown")

PATH_TO_DECISION = {
    "licensing_sprint": DecisionType.sprint,
    "codevelopment_sprint": DecisionType.sprint,
    "venture_sprint": DecisionType.sprint,
    "maturation_sprint": DecisionType.sprint,
    "direct_licensing": DecisionType.license,
    "park": DecisionType.park,
    "watch": DecisionType.park,
    "release": DecisionType.reject,
}

WATCH_REVIEW_DAYS = 91  # watch-listed assets are re-screened quarterly
WATCH_CAP_DAYS = 730  # "the normal watch period is capped at 24 months"


class GateError(ValueError):
    """A move was refused because its gate is not met (message says what's missing)."""


# -- stage ------------------------------------------------------------------
def get_stage(session: Session, asset_id: uuid.UUID) -> str:
    row = session.execute(select(AssetStage).where(AssetStage.asset_id == asset_id)).scalar_one_or_none()
    return row.stage if row else "screen"


def stage_history(session: Session, asset_id: uuid.UUID) -> list[StageEvent]:
    return list(session.execute(
        select(StageEvent).where(StageEvent.asset_id == asset_id).order_by(StageEvent.at)
    ).scalars())


def _set_stage(session: Session, asset_id: uuid.UUID, to: str, *, actor: str, note: str | None) -> None:
    if to not in STAGES:
        raise ValueError(f"unknown stage {to!r}")
    row = session.execute(select(AssetStage).where(AssetStage.asset_id == asset_id)).scalar_one_or_none()
    before = row.stage if row else "screen"
    if row is None:
        row = AssetStage(asset_id=asset_id, stage=to)
        session.add(row)
    row.stage = to
    session.add(StageEvent(asset_id=asset_id, from_stage=before, to_stage=to, actor=actor, note=note))
    session.commit()


def set_wave(session: Session, asset_id: uuid.UUID, wave: str | None) -> None:
    row = session.execute(select(AssetStage).where(AssetStage.asset_id == asset_id)).scalar_one_or_none()
    if row is None:
        row = AssetStage(asset_id=asset_id, stage="screen")
        session.add(row)
    row.wave = wave or None
    session.commit()


# -- Step 1: TTO screening confirmation --------------------------------------
def record_screening(
    session: Session,
    asset: Asset,
    *,
    dormancy_status: str,
    rights_status: str,
    know_how_holder: str | None,
    inactivity_reason: str,
    reason_source: str,
    checked_by: str,
    note: str | None = None,
) -> ScreeningCheck:
    if dormancy_status not in DORMANCY_STATUSES:
        raise ValueError(f"dormancy_status must be one of {list(DORMANCY_STATUSES)}")
    if rights_status not in RIGHTS_STATUSES:
        raise ValueError(f"rights_status must be one of {list(RIGHTS_STATUSES)}")
    if reason_source not in REASON_SOURCES:
        raise ValueError(f"reason_source must be one of {list(REASON_SOURCES)}")
    row = ScreeningCheck(
        asset_id=asset.id,
        dormancy_status=dormancy_status,
        rights_status=rights_status,
        know_how_holder=(know_how_holder or "").strip() or None,
        inactivity_reason=inactivity_reason or "unknown",
        reason_source=reason_source,
        note=(note or "").strip() or None,
        checked_by=checked_by,
    )
    session.add(row)
    session.commit()
    return row


def latest_screening(session: Session, asset_id: uuid.UUID) -> ScreeningCheck | None:
    return session.execute(
        select(ScreeningCheck).where(ScreeningCheck.asset_id == asset_id)
        .order_by(ScreeningCheck.checked_at.desc()).limit(1)
    ).scalars().first()


# -- gates ------------------------------------------------------------------
def gate_screen(session: Session, asset_id: uuid.UUID) -> Gate:
    sc = latest_screening(session, asset_id)
    if sc is None:
        return Gate(False, ["the TTO has not yet confirmed status, rights and know-how holder"])
    reasons = []
    if sc.dormancy_status != "stalled":
        reasons.append(f"TTO status: {DORMANCY_STATUSES[sc.dormancy_status].lower()}")
    if sc.rights_status == "co_ownership_unresolved":
        reasons.append("co-ownership must be resolved with the rights holders before outreach")
    elif sc.rights_status == "restricted":
        reasons.append("rights are restricted by an existing agreement")
    elif sc.rights_status == "unknown":
        reasons.append("rights not yet checked")
    if not sc.know_how_holder:
        reasons.append("no named person who holds the know-how")
    return Gate(not reasons, reasons)


def gate_map(session: Session, asset_id: uuid.UUID) -> Gate:
    from .matching import get_need_hypotheses

    if get_need_hypotheses(session, asset_id):
        return Gate(True, [])
    return Gate(False, ["no named adopters yet — generate the customer and producer lists"])


def gate_decide(session: Session, asset_id: uuid.UUID) -> Gate:
    from .sprints import current_sprint

    sprint = current_sprint(session, asset_id)
    if sprint is not None and sprint.status == "running":
        return Gate(True, [])
    return Gate(False, ["the committee has not chosen a path and named a lead yet"])


def gate_execute(session: Session, asset_id: uuid.UUID) -> Gate:
    from .sprints import current_sprint

    sprint = current_sprint(session, asset_id)
    if sprint is not None and sprint.status == "completed":
        return Gate(True, [])
    return Gate(False, ["the sprint has not passed its final gate with a recorded output"])


def get_stage_row(session: Session, asset_id: uuid.UUID) -> AssetStage | None:
    return session.execute(select(AssetStage).where(AssetStage.asset_id == asset_id)).scalar_one_or_none()


def latest_filing(session: Session, asset_id: uuid.UUID):
    from .db.models import FilingDecision

    return session.execute(
        select(FilingDecision).where(FilingDecision.asset_id == asset_id)
        .order_by(FilingDecision.decided_at.desc()).limit(1)
    ).scalars().first()


def gate_brief(session: Session, asset_id: uuid.UUID) -> Gate:
    """New IP: the day-zero brief is done when adopters are named and the moment's
    own condition is met (filing decided / owner and next step named)."""
    row = get_stage_row(session, asset_id)
    reasons = list(gate_map(session, asset_id).reasons)
    trigger = row.trigger if row else None
    if trigger == "disclosure" and latest_filing(session, asset_id) is None:
        reasons.append("the TTO has not recorded the filing decision")
    if trigger == "project_end" and not (row.owner and row.next_step):
        reasons.append("name an owner and a next step before the consortium dissolves")
    if trigger == "doctoral" and not row.owner:
        reasons.append("name who takes the result forward after the candidate leaves")
    return Gate(not reasons, reasons)


GATES = {
    "brief": gate_brief,
    "screen": gate_screen,
    "map_adopters": gate_map,
    "validate": fit_gate,
    "decide": gate_decide,
    "execute": gate_execute,
}


def gate_for(session: Session, asset_id: uuid.UUID) -> Gate | None:
    stage = get_stage(session, asset_id)
    fn = GATES.get(stage)
    return fn(session, asset_id) if fn else None


# -- moves --------------------------------------------------------------------
def advance(session: Session, asset: Asset, *, actor: str, note: str | None = None) -> str:
    """Move to the next step, if (and only if) the current step's gate is met."""
    cur = get_stage(session, asset.id)
    if cur not in GATES:
        raise GateError(f"the asset is {STAGE_LABELS[cur].lower()}, not in an active step")
    gate = GATES[cur](session, asset.id)
    if not gate.ok:
        raise GateError("; ".join(gate.reasons))
    nxt = "validate" if cur == "brief" else FLOW[FLOW.index(cur) + 1]
    _set_stage(session, asset.id, nxt, actor=actor, note=note)
    return nxt


def send_back(session: Session, asset: Asset, to: str, *, actor: str, note: str) -> None:
    """Return to an earlier step (e.g. the committee asks for more validation)."""
    cur = get_stage(session, asset.id)
    if to not in FLOW or cur not in FLOW or FLOW.index(to) >= FLOW.index(cur):
        raise GateError("can only send an asset back to an earlier step")
    if not note or not note.strip():
        raise GateError("say why the asset goes back")
    _set_stage(session, asset.id, to, actor=actor, note=note)


def exclude(session: Session, asset: Asset, *, actor: str, note: str | None = None) -> None:
    """Take an asset out of the pipeline when the TTO says it is not dormant."""
    sc = latest_screening(session, asset.id)
    if sc is None or sc.dormancy_status not in ("active_development", "non_commercial"):
        raise GateError("only an asset the TTO marked as active or non-commercial can be excluded")
    _set_stage(session, asset.id, "excluded", actor=actor, note=note or DORMANCY_STATUSES[sc.dormancy_status])


def park(
    session: Session,
    asset: Asset,
    *,
    kind: str,
    reason: str,
    created_by: str,
    condition: str | None = None,
    evidence: str | None = None,
    review_date: date | None = None,
    owner: str | None = None,
    approved_by: str | None = None,
    today: date | None = None,
) -> ParkRecord:
    """Park, watch-list or release — always with a reason; park/watch also with a
    testable condition for reconsideration and a review date; release with the
    university's approval."""
    today = today or date.today()
    if kind not in ("park", "watch", "release"):
        raise ValueError("kind must be park, watch or release")
    if not reason or not reason.strip():
        raise GateError("a park record needs a reason")
    if kind in ("park", "watch") and not (condition and condition.strip()):
        raise GateError("park and watch need a testable condition for reconsideration")
    if kind == "release" and not (approved_by and approved_by.strip()):
        raise GateError("release requires the university's approval (approved by)")
    watch_until = None
    if kind == "watch":
        review_date = review_date or today + timedelta(days=WATCH_REVIEW_DAYS)
        watch_until = today + timedelta(days=WATCH_CAP_DAYS)
    elif kind == "park":
        review_date = review_date or today + timedelta(days=WATCH_REVIEW_DAYS * 2)

    for open_rec in session.execute(
        select(ParkRecord).where(ParkRecord.asset_id == asset.id, ParkRecord.closed_at.is_(None))
    ).scalars():
        open_rec.closed_at = datetime.now(timezone.utc)
    rec = ParkRecord(
        asset_id=asset.id, kind=kind, reason=reason.strip(),
        evidence=(evidence or "").strip() or None, condition=(condition or "").strip() or None,
        review_date=review_date, watch_until=watch_until, owner=owner,
        approved_by=approved_by, created_by=created_by,
    )
    session.add(rec)
    session.commit()
    _set_stage(session, asset.id, {"park": "parked", "watch": "watch", "release": "released"}[kind],
               actor=created_by, note=reason)
    return rec


def open_park_record(session: Session, asset_id: uuid.UUID) -> ParkRecord | None:
    return session.execute(
        select(ParkRecord).where(ParkRecord.asset_id == asset_id, ParkRecord.closed_at.is_(None))
        .order_by(ParkRecord.created_at.desc()).limit(1)
    ).scalars().first()


def reopen(session: Session, asset: Asset, *, actor: str, new_evidence: str) -> None:
    """A parked / watch-listed asset returns to the fit gate only on new evidence."""
    if get_stage(session, asset.id) not in ("parked", "watch"):
        raise GateError("only parked or watch-listed assets can be reopened")
    if not new_evidence or not new_evidence.strip():
        raise GateError("reopening needs the new evidence that meets the condition")
    rec = open_park_record(session, asset.id)
    if rec is not None:
        rec.closed_at = datetime.now(timezone.utc)
        session.commit()
    _set_stage(session, asset.id, "validate", actor=actor, note=f"reopened on new evidence: {new_evidence}")


# -- Step 4: the committee decides -------------------------------------------
def committee_decide(
    session: Session,
    asset: Asset,
    *,
    path: str,
    decided_by: str,
    trl_cfg,
    sprint_specs: dict | None = None,
    sprint_lead: str | None = None,
    rationale: str | None = None,
    readiness: str | None = None,
    vehicle: str | None = None,
    park_condition: str | None = None,
    approved_by: str | None = None,
    today: date | None = None,
) -> CommitteeDecision:
    """Record the committee's path, snapshot the Engine's suggestion and the
    diagnosis, then start the sprint (Execute) or park/watch/release the asset."""
    from .repository import get_score
    from .routing import EXECUTE_PATHS, PARK_PATHS, compute_routing
    from .sprints import load_sprints_config, start_sprint

    if get_stage(session, asset.id) != "decide":
        raise GateError("the committee decides on assets that passed the fit gate (step 4)")
    if path not in EXECUTE_PATHS + PARK_PATHS:
        raise ValueError(f"unknown path {path!r}")
    if path in EXECUTE_PATHS and not (sprint_lead and sprint_lead.strip()):
        raise GateError("the committee names the responsible person when it routes the asset")

    suggestion = compute_routing(session, asset.id, trl_cfg=trl_cfg)
    score = get_score(session, asset.id)
    decision = CommitteeDecision(
        asset=asset,
        decision=PATH_TO_DECISION[path],
        decided_by=decided_by,
        rationale=(rationale or "").strip() or None,
        engine_routing=score.routing if score else None,
        engine_score=score.ventureability if score else None,
        engine_coverage=score.coverage if score else None,
        path=path,
        readiness=readiness,
        vehicle=vehicle,
        sprint_lead=(sprint_lead or "").strip() or None,
        engine_path=suggestion.suggested_path,
    )
    session.add(decision)
    session.commit()

    if path in EXECUTE_PATHS:
        start_sprint(session, asset, path=path, lead=sprint_lead,
                     specs=sprint_specs or load_sprints_config(), started_on=today)
        from .routing import PATH_LABELS

        _set_stage(session, asset.id, "execute", actor=decided_by,
                   note=f"committee: {PATH_LABELS[path]} led by {sprint_lead}")
    else:
        park(session, asset, kind=path, reason=rationale or f"committee decision: {path}",
             created_by=decided_by, condition=park_condition, approved_by=approved_by, today=today)
    return decision


def agreement_rate(session: Session) -> tuple[int, int]:
    """(agreements, decisions) between the Engine's suggested path and the
    committee's choice — the method monitors this towards 80%. Not evidence of
    commercial success."""
    rows = session.execute(
        select(CommitteeDecision).where(CommitteeDecision.path.is_not(None),
                                        CommitteeDecision.engine_path.is_not(None))
    ).scalars().all()
    return sum(1 for r in rows if r.path == r.engine_path), len(rows)


# -- Step 5: sprint gates move the asset --------------------------------------
def sprint_pass_gate(session: Session, asset: Asset, *, by: str, note: str | None = None,
                     output: str | None = None, today: date | None = None) -> None:
    from .sprints import current_sprint, pass_gate

    sprint = current_sprint(session, asset.id)
    if sprint is None:
        raise GateError("no sprint running")
    pass_gate(session, sprint, by=by, note=note, output=output, today=today)
    if sprint.status == "completed":
        _set_stage(session, asset.id, "done", actor=by, note=f"sprint output: {sprint.output}")


def sprint_stop(session: Session, asset: Asset, *, by: str, note: str, reroute: bool = False,
                condition: str | None = None, today: date | None = None) -> None:
    from .sprints import current_sprint, stop_sprint

    sprint = current_sprint(session, asset.id)
    if sprint is None:
        raise GateError("no sprint running")
    stop_sprint(session, sprint, by=by, note=note, reroute=reroute, today=today)
    if reroute:
        _set_stage(session, asset.id, "decide", actor=by, note=f"sprint re-routed: {note}")
    else:
        park(session, asset, kind="park", reason=f"sprint stopped: {note}", created_by=by,
             condition=condition or "new evidence that removes the reason the sprint stopped",
             today=today)


# -- the one thing to do next -----------------------------------------------
@dataclass
class NextAction:
    stage: str
    who: str
    what: str
    blocked_by: list[str] = field(default_factory=list)
    due: date | None = None
    overdue: bool = False


def next_action(session: Session, asset_id: uuid.UUID, *, today: date | None = None) -> NextAction:
    from .sprints import current_sprint, next_gate

    today = today or date.today()
    stage = get_stage(session, asset_id)
    if stage == "brief":
        row = get_stage_row(session, asset_id)
        gate = gate_brief(session, asset_id)
        due = row.deadline if row else None
        if gate.ok:
            return NextAction(stage, "T2M Unit", "Brief done — start the adopter conversations (fit gate)",
                              due=due, overdue=bool(due and due < today))
        if row and row.trigger == "disclosure" and latest_filing(session, asset_id) is None:
            return NextAction(stage, "TTO", "Decide whether, where and how broadly to file, using the day-zero brief",
                              gate.reasons, due=due, overdue=bool(due and due < today))
        what = {"doctoral": "Meet potential adopters before the candidate leaves",
                "project_end": "Name an owner and a next step before the consortium dissolves"}.get(
                    row.trigger if row else "", "Complete the day-zero brief")
        return NextAction(stage, "T2M Unit", what, gate.reasons, due=due, overdue=bool(due and due < today))
    if stage == "screen":
        sc = latest_screening(session, asset_id)
        if sc is None:
            return NextAction(stage, "TTO", "Confirm status, rights and know-how holder; "
                              "confirm or correct the Engine's reason for inactivity")
        if sc.dormancy_status in ("active_development", "non_commercial"):
            return NextAction(stage, "TTO", "Not dormant — take it out of the pipeline")
        gate = gate_screen(session, asset_id)
        if gate.ok:
            return NextAction(stage, "T2M Unit", "Shortlist: move to adopter mapping")
        return NextAction(stage, "TTO", "Resolve before outreach", gate.reasons)
    if stage == "map_adopters":
        gate = gate_map(session, asset_id)
        if gate.ok:
            return NextAction(stage, "T2M Fellows", "Review the two adopter lists and start interviews")
        return NextAction(stage, "T2M Fellows", "Generate the customer and producer lists", gate.reasons)
    if stage == "validate":
        from .db.models import NeedOutcome
        from .fit import latest_fits

        from .followup import next_reply_due, silences
        from .worklist import load_worklist_config

        gate = fit_gate(session, asset_id)
        if gate.ok:
            return NextAction(stage, "T2M Unit", "Fit gate passed — send to the committee")
        fits = latest_fits(session, asset_id)
        wcfg = load_worklist_config()
        reply = next_reply_due(session, asset_id, today=today, cfg=wcfg)
        chase = [s for s in silences(session, asset_id, today=today, cfg=wcfg) if s.due]
        late = dict(due=reply, overdue=bool(reply and reply < today))
        if chase:
            names = ", ".join(s.company_name for s in chase)
            return NextAction(stage, "T2M Fellows", f"Follow up {names} (no reply for {chase[0].days} days) — "
                              "or interview another named adopter, or park with a condition", gate.reasons, **late)
        if fits and not any(v.outcome is NeedOutcome.need_confirmed for v in fits):
            what = ("Wait for the reply to the follow-up — meanwhile interview another named adopter"
                    if reply else "No adopter has confirmed the need yet — interview another named adopter, "
                    "or park with a condition")
            return NextAction(stage, "T2M Fellows", what, gate.reasons, **late)
        if fits:
            return NextAction(stage, "T2M Fellows", "Complete the fit record and get the company to "
                              "confirm the summary", gate.reasons, **late)
        return NextAction(stage, "T2M Fellows", "Interview the named adopters and write fit records",
                          gate.reasons)
    if stage == "decide":
        return NextAction(stage, "Deal-flow committee", "Choose the path on the routing matrix and name the lead")
    if stage == "execute":
        sprint = current_sprint(session, asset_id)
        gate = next_gate(sprint) if sprint else None
        if gate is not None:
            return NextAction(stage, sprint.lead, f"Sprint gate: {gate.name}", due=gate.due_on,
                              overdue=gate.due_on < today)
        return NextAction(stage, "Sprint lead", "Record the sprint outcome")
    if stage in ("parked", "watch"):
        rec = open_park_record(session, asset_id)
        if rec is not None:
            return NextAction(stage, rec.owner or "T2M Unit", f"Review: {rec.condition}",
                              due=rec.review_date, overdue=bool(rec.review_date and rec.review_date < today))
        return NextAction(stage, "T2M Unit", "Review the park record")
    return NextAction(stage, "—", "Nothing to do")


# -- the board ---------------------------------------------------------------
def pipeline(session: Session, *, today: date | None = None) -> dict[str, list[tuple[Asset, NextAction]]]:
    """Every asset grouped by stage, with its next action (assets with no stage
    row are in Step 1)."""
    stages = {r.asset_id: r.stage for r in session.execute(select(AssetStage)).scalars()}
    out: dict[str, list] = {s: [] for s in STAGES}
    for asset in session.execute(select(Asset).order_by(Asset.created_at)).scalars():
        stage = stages.get(asset.id, "screen")
        out[stage].append((asset, next_action(session, asset.id, today=today)))
    return out


# -- new IP: the light track (Excellence §1.2.5) -----------------------------
def start_new_ip(session: Session, asset: Asset, *, trigger: str, actor: str,
                 deadline: date | None = None, owner: str | None = None, note: str | None = None) -> None:
    """Put a newly created asset on the light track: the day-zero brief replaces
    steps 1-2 (it is not dormant — the point is to prevent dormancy)."""
    if trigger not in TRIGGERS:
        raise ValueError(f"trigger must be one of {list(TRIGGERS)}")
    row = get_stage_row(session, asset.id)
    if row is not None and (row.stage != "screen" or stage_history(session, asset.id)):
        raise GateError("only an asset that has not entered the flow yet can start the new-IP track")
    if row is None:
        row = AssetStage(asset_id=asset.id, stage="brief")
        session.add(row)
    row.stage = "brief"
    row.track = "new_ip"
    row.trigger = trigger
    row.deadline = deadline
    row.owner = (owner or "").strip() or None
    session.add(StageEvent(asset_id=asset.id, from_stage=None, to_stage="brief", actor=actor,
                           note=note or TRIGGERS[trigger]))
    session.commit()


def set_owner(session: Session, asset: Asset, *, owner: str | None, next_step: str | None,
              deadline: date | None = None) -> None:
    row = get_stage_row(session, asset.id)
    if row is None:
        row = AssetStage(asset_id=asset.id, stage="screen")
        session.add(row)
    row.owner = (owner or "").strip() or None
    row.next_step = (next_step or "").strip() or None
    if deadline is not None:
        row.deadline = deadline
    session.commit()


def record_filing(session: Session, asset: Asset, *, decision: str, decided_by: str,
                  territories: str | None = None, scope_note: str | None = None,
                  early_adopters: str | None = None, rationale: str | None = None):
    """The TTO's filing decision at disclosure, informed by the day-zero brief.
    Filing authority remains institutional (permission ``file``)."""
    from .db.models import FilingDecision

    if decision not in FILING_DECISIONS:
        raise ValueError(f"decision must be one of {list(FILING_DECISIONS)}")
    row = FilingDecision(asset_id=asset.id, decision=decision, territories=territories or None,
                         scope_note=scope_note or None, early_adopters=early_adopters or None,
                         rationale=rationale or None, decided_by=decided_by)
    session.add(row)
    session.commit()
    return row
