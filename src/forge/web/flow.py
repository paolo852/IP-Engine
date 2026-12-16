"""Web layer for the five-step flow: the asset-page context and one POST action
per step. Every action redirects back to the asset page with a plain-language
note (what happened) or error (exactly what is missing) — the UI never hides why
a step cannot move.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..governance import AuthorizationError, authorize

STEP_PERMISSION = {"screen": "screen", "map_adopters": "match", "validate": "validate", "brief": "validate"}
# The permission needed to act on an asset in each stage (for the "your role" notice).
ACT_PERMISSION = dict(STEP_PERMISSION, decide="decide", execute="run_sprint", parked="validate",
                      watch="validate", done="record_outcome")


def _parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _yes(value: str | None) -> bool | None:
    return True if value in ("on", "yes", "true", "1") else None


def stepper(session, asset_id, stage: str) -> list[dict]:
    """The 1-5 step indicator: done / current / todo (off-flow: up to the furthest
    step the asset reached)."""
    from ..workflow import FLOW, STAGE_LABELS, get_stage_row, stage_history

    row = get_stage_row(session, asset_id)
    if row is not None and row.track == "new_ip":
        return _light_stepper(stage)
    steps = FLOW[:5]
    if stage in steps:
        reached = steps.index(stage)
    elif stage == "done":
        reached = len(steps)
    else:
        seen = [steps.index(e.from_stage) for e in stage_history(session, asset_id)
                if e.from_stage in steps]
        reached = max(seen) if seen else 0
    out = []
    for i, key in enumerate(steps):
        state = "done" if i < reached else ("current" if i == reached and stage in steps else "todo")
        if stage not in steps and stage != "done" and i == reached:
            state = "stopped"
        num, _, name = STAGE_LABELS[key].partition(" · ")
        out.append({"key": key, "num": num, "name": name, "state": state})
    return out


def _light_stepper(stage: str) -> list[dict]:
    """New IP: the day-zero brief replaces steps 1-2, then the shared steps."""
    from ..workflow import LIGHT_FLOW, STAGE_LABELS

    steps = LIGHT_FLOW[:4]
    reached = steps.index(stage) if stage in steps else (len(steps) if stage == "done" else 0)
    out = []
    for i, key in enumerate(steps):
        state = "done" if i < reached else ("current" if i == reached and stage in steps else "todo")
        if stage not in steps and stage != "done" and i == reached:
            state = "stopped"
        name = STAGE_LABELS[key].partition(" · ")[2] or STAGE_LABELS[key]
        out.append({"key": key, "num": str(i + 1), "name": name, "state": state})
    return out


def asset_flow_context(session, asset, principal, can, cfgs: dict, *, today: date | None = None) -> dict:
    """Everything the stepper page needs for one asset."""
    from ..db.models import Company
    from ..diagnosis import diagnose_asset
    from ..enrichment.assessment import SECTIONS, build_card, load_assessment_config
    from ..enrichment.opportunity import DIRECTIONS
    from ..matching.discovery import candidates_view, load_discovery_config
    from ..enrichment.opportunity import FIELDS as OPP_FIELDS
    from ..enrichment.opportunity import opportunities_view
    from ..enrichment.dossier import CONFIDENTIALITY, DOC_KINDS, EVENT_TYPES, FACT_TYPES, dossier_view
    from ..fit import ADOPTER_ROLES, REQUIRED_FIELDS, fit_gate, latest_fits, missing_for_gate
    from ..matching import build_company_lists, get_need_hypotheses
    from ..routing import MATRIX, PATH_LABELS, READINESS_LABELS, VEHICLE_LABELS, compute_routing
    from ..sprints import current_sprint, load_sprints_config, next_gate
    from ..validation import build_questionnaire, latest_trl_check
    from ..workflow import (
        DORMANCY_STATUSES,
        RIGHTS_STATUSES,
        STAGE_LABELS,
        STAGE_OWNERS,
        gate_for,
        get_stage,
        latest_screening,
        next_action,
        open_park_record,
        stage_history,
    )

    from ..renewal import DECISIONS, load_renewal_config, renewal_brief
    from ..workflow import FILING_DECISIONS, TRIGGERS, get_stage_row, latest_filing

    today = today or date.today()
    stage = get_stage(session, asset.id)
    stage_row = get_stage_row(session, asset.id)
    renewal_cfg = load_renewal_config(f"{cfgs['config_dir']}/renewal.yaml")
    renewal = None
    if asset.asset_type.value == "patent":
        renewal = renewal_brief(session, asset, today=today, cfg=renewal_cfg, trl_cfg=cfgs["trl"],
                                diagnosis_cfgs=cfgs["diagnosis"])
        if renewal.due_on is None:
            renewal = None
    from ..db.models import RenewalDecision, WsCapability

    renewals = list(session.query(RenewalDecision).filter_by(asset_id=asset.id)
                    .order_by(RenewalDecision.due_on.desc()))
    diagnosis = diagnose_asset(session, asset, **cfgs["diagnosis"])
    from ..causes import load_causes_config
    from ..enrichment.dossier import may_see as _may_see

    causes_cfg = load_causes_config(f"{cfgs['config_dir']}/causes.yaml")
    from ..causes import diagnose_causes, gather as gather_causes
    from ..priority import gather as gather_priority, load_priority_config, prioritise

    cause_inputs = gather_causes(session, asset, diagnosis, may_see=lambda d: _may_see(d, principal, can))
    causes = diagnose_causes(cause_inputs, causes_cfg)
    priority_cfg = load_priority_config(f"{cfgs['config_dir']}/priority.yaml")
    priority = prioritise(
        gather_priority(session, asset, diagnosis, causes, cause_inputs,
                        patent_term_years=cfgs["diagnosis"]["cfg"].patent_term_years, today=today),
        priority_cfg, outside_lab_words=causes_cfg.get("outside_lab_words", []))
    specs = load_sprints_config(f"{cfgs['config_dir']}/sprints.yaml")
    sprint = current_sprint(session, asset.id)
    hyp_companies = []
    seen = set()
    for h in get_need_hypotheses(session, asset.id):
        if h.company_id not in seen:
            seen.add(h.company_id)
            hyp_companies.append(h.company)
    others = [c for c in session.query(Company).order_by(Company.name) if c.id not in seen]
    fits = latest_fits(session, asset.id)

    # Companies tab: where each tie comes from (type, source, layer) and the last contact.
    from ..db.models import Relationship
    from ..worklist import last_activity, load_worklist_config, stuck_days

    lists = build_company_lists(session, asset.id, principal=principal, governance=cfgs["gov"])
    listed = {e.company_id for e in lists.customer + lists.producer}
    ties: dict = {}
    if listed:
        for r in session.query(Relationship).filter(Relationship.company_id.in_(listed)):
            ties.setdefault(r.company_id, []).append(r)
    last_contact = {}
    for v in fits:
        when = v.interview_date or (v.recorded_at.date() if v.recorded_at else None)
        prev = last_contact.get(v.company_id)
        if prev is None or (when and prev[0] and when > prev[0]):
            last_contact[v.company_id] = (when, v.outcome.value.replace("_", " "))

    # Adopters that have not answered, and the follow-ups sent so far ("Follow up").
    from ..followup import CHANNELS as FOLLOW_UP_CHANNELS
    from ..followup import follow_ups, silences

    wcfg = load_worklist_config(f"{cfgs['config_dir']}/worklist.yaml")
    silent = silences(session, asset.id, today=today, cfg=wcfg)
    follow_up_log = follow_ups(session, asset.id)
    for f in follow_up_log:
        prev = last_contact.get(f.company_id)
        if prev is None or (prev[0] and f.sent_at.date() > prev[0]):
            last_contact[f.company_id] = (f.sent_at.date(), "followed up")

    from ..db.models import RelationshipType
    from ..graph.tacit import TRACK_WORDS, load_tacit_config, tips_for
    from ..graph.tacit import is_open as is_tie_open

    tacit_cfg = load_tacit_config(f"{cfgs['config_dir']}/tacit.yaml")

    # Non-blocking "to complete" flags, kept apart from the gate's blocking conditions.
    open_stage = stage in ("brief", "screen", "map_adopters", "validate", "decide", "execute")
    trl_row = latest_trl_check(session, asset.id)
    to_complete = []
    if open_stage and stage != "execute" and trl_row is None:
        to_complete.append("inventor TRL not asked yet")
    if open_stage and not (stage_row and stage_row.owner):
        to_complete.append("no named owner")
    idle = stuck_days(stage, last_activity(session).get(asset.id), today, wcfg)
    if idle:
        to_complete.append(f"no recorded movement for {idle} days")

    return {
        "silences": silent,
        "follow_up_log": follow_up_log,
        "FOLLOW_UP_CHANNELS": FOLLOW_UP_CHANNELS,
        "follow_up_default": (today + timedelta(days=wcfg.reply_window_days)).isoformat(),
        "follow_up_min": (today + timedelta(days=1)).isoformat(),
        "lists_ties": ties,
        "last_contact": last_contact,
        "to_complete": to_complete,
        "stuck": idle,
        "stage": stage,
        "stage_label": STAGE_LABELS[stage],
        "stage_owner": STAGE_OWNERS.get(stage, ""),
        "steps": stepper(session, asset.id, stage),
        "action": next_action(session, asset.id, today=today),
        "gate": gate_for(session, asset.id),
        "screening": latest_screening(session, asset.id),
        "diagnosis": diagnosis,
        "causes": causes,
        "priority": priority,
        "timedelta_1": timedelta(days=1),
        "evaluation_runs": __import__("forge.evaluation", fromlist=["runs_for"]).runs_for(session, asset.id)[:5],
        "priority_weights": priority_cfg["weights"],
        "cause_labels": {k: v["label"] for k, v in causes_cfg["causes"].items() if k != "information_gap"},
        "routing": compute_routing(session, asset.id, trl_cfg=cfgs["trl"]),
        "lists": lists,
        "fits": [(v, missing_for_gate(v)) for v in fits],
        "fit_gate": fit_gate(session, asset.id),
        "adopter_companies": hyp_companies,
        "other_companies": others,
        "sprint": sprint,
        "sprint_spec": specs.get(sprint.path) if sprint else None,
        "sprint_next_gate": next_gate(sprint) if sprint else None,
        "park_record": open_park_record(session, asset.id),
        "trl": trl_row,
        "trl_form": build_questionnaire(cfgs["trl"]),
        "history": stage_history(session, asset.id),
        "today": today,
        "DORMANCY_STATUSES": DORMANCY_STATUSES,
        "RIGHTS_STATUSES": RIGHTS_STATUSES,
        "ADOPTER_ROLES": list(ADOPTER_ROLES),
        "REQUIRED_FIELDS": REQUIRED_FIELDS,
        "PATH_LABELS": PATH_LABELS,
        "VEHICLE_LABELS": VEHICLE_LABELS,
        "READINESS_LABELS": READINESS_LABELS,
        "MATRIX": MATRIX,
        "SPRINT_SPECS": specs,
        "barrier_labels": {k: v["label"] for k, v in cfgs["diagnosis"]["cfg"].barriers.items()},
        "can_act": can(principal, ACT_PERMISSION[stage]) if stage in ACT_PERMISSION else True,
        "can": {p: can(principal, p) for p in (
            "screen", "match", "validate", "record_trl", "decide", "run_sprint",
            "record_outcome", "delete_asset", "renew", "file", "open_capability")},
        # new IP (Excellence §1.2.5)
        "track": stage_row.track if stage_row else "stock",
        "stage_row": stage_row,
        "filing": latest_filing(session, asset.id),
        "TRIGGERS": TRIGGERS,
        "FILING_DECISIONS": FILING_DECISIONS,
        "can_start_new_ip": stage == "screen" and not stage_history(session, asset.id)
        and asset.asset_type.value != "patent",
        # renewal (Excellence §1.2.5, "At renewal")
        "renewal": renewal,
        "renewal_window": renewal_cfg.window_days,
        "renewal_expand": renewal_cfg.expand_within_days,
        "renewal_decided": next((r for r in renewals if renewal and r.due_on == renewal.due_on), None),
        "renewals": renewals,
        "RENEWAL_DECISIONS": DECISIONS,
        "capability": session.query(WsCapability).filter_by(asset_id=asset.id).first(),
        # Layer 2: "I know this company" (only while the asset is entering matching)
        "tie_open": is_tie_open(stage, tacit_cfg),
        "tie_stages": tacit_cfg.open_in_stages,
        "tips": tips_for(session, asset.id),
        "can_report_tie": can(principal, "report_tie"),
        "can_verify_tie": can(principal, "verify_tie"),
        "TIE_TYPES": [t.value for t in RelationshipType],
        "TRACK_WORDS": TRACK_WORDS,
        # Asset dossier (T25): dated documents and the quoted facts read from them
        "dossier": dossier_view(session, asset.id, principal, can),
        "can_dossier": can(principal, "dossier"),
        "DOC_KINDS": DOC_KINDS,
        "CONFIDENTIALITY": CONFIDENTIALITY,
        "FACT_TYPES": FACT_TYPES,
        "EVENT_TYPES": EVENT_TYPES,
        # Technology assessment card (T26)
        "card": build_card(session, asset, principal, can,
                           load_assessment_config(f"{cfgs['config_dir']}/assessment.yaml")),
        "SECTIONS": SECTIONS,
        # Opportunities with the requirement gap (T27)
        "opps": opportunities_view(session, asset, principal, can),
        "OPP_FIELDS": OPP_FIELDS,
        # Company discovery beyond the graph (T28)
        "discovery": candidates_view(session, asset.id),
        "DISCOVERY_ROLES": (load_discovery_config(f"{cfgs['config_dir']}/discovery.yaml").get("roles") or {}),
        "can_match": can(principal, "match"),
        "DIRECTIONS": DIRECTIONS,
        "dossier_licences": ["public", "free", "synthetic"] if cfgs["gov"].mode == "development"
        else ["internal", "public", "free", "synthetic"],
    }


def discovery_sources(config_dir: str):
    """(CORDIS index | None, EPO OPS client | None, entity markers) — free public sources only."""
    import os

    from ..config import _read_yaml
    from ..streams.entities import markers_from_config
    from ..streams.s1_public import load_index

    try:
        streams = _read_yaml(f"{config_dir}/streams.yaml") or {}
    except Exception:  # noqa: BLE001
        streams = {}
    public = ((streams.get("s1_funding") or {}).get("public") or {})
    index = load_index(public.get("corpus_path"))
    if index is not None and not any(getattr(p, "orgs", None) for p in index.projects[:5000]):
        index = None  # an old corpus without participants: reload with `forge public-funding load`
    client = None
    if os.environ.get("FORGE_EPO_OPS_KEY"):
        try:
            from ..config import load_connectors_config
            from ..connectors.epo_ops import OpsClient, OpsSettings
            from ..streams.s2_patents import OpsS2Client

            client = OpsS2Client(OpsClient(OpsSettings.from_config(
                load_connectors_config(f"{config_dir}/connectors.yaml"))))
        except Exception:  # noqa: BLE001 - EPO is optional
            client = None
    academic, corporate = markers_from_config(streams.get("s2_patents") or {})
    return index, client, {"academic_markers": academic, "corporate_markers": corporate}


def register_flow_routes(app: FastAPI, *, session_factory, principal_fn, gov, cfgs: dict, templates=None) -> None:
    """POST /asset/{id}/flow/<action> — one route per step action."""
    from ..repository import get_asset

    _BACK = ("/renewals", "/portfolio", "/my-work")  # pages that post here and want the user back

    def _go(asset_id, *, note=None, error=None, back: str | None = None, anchor: str = "step"):
        q = f"?error={quote(error)}" if error else (f"?note={quote(note)}" if note else "")
        if back in _BACK:
            return RedirectResponse(url=f"{back}{q}", status_code=303)
        return RedirectResponse(url=f"/asset/{asset_id}{q}#{anchor}", status_code=303)

    def _run(asset_id: str, permission: str | None, fn, back: str | None = None, anchor: str = "step"):
        principal = principal_fn()
        if permission:
            try:
                authorize(principal, permission, gov)
            except AuthorizationError as exc:
                raise HTTPException(status_code=403, detail=str(exc))
        try:
            aid = uuid.UUID(asset_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="invalid asset id")
        session = session_factory()
        try:
            asset = get_asset(session, aid)
            if asset is None:
                raise HTTPException(status_code=404, detail="asset not found")
            try:
                note = fn(session, asset, principal)
            except (ValueError, AuthorizationError) as exc:  # GateError is a ValueError
                session.rollback()
                return _go(asset_id, error=str(exc), back=back, anchor=anchor)
            return _go(asset_id, note=note, back=back, anchor=anchor)
        finally:
            session.close()

    @app.post("/asset/{asset_id}/flow/screening")
    def flow_screening(asset_id: str, dormancy_status: str = Form(...), rights_status: str = Form(...),
                       know_how_holder: str = Form(""), inactivity_reason: str = Form("unknown"),
                       engine_reason: str = Form(""), note: str = Form("")):
        from ..workflow import record_screening

        def fn(session, asset, principal):
            source = ("unknown" if inactivity_reason == "unknown"
                      else "engine_confirmed" if inactivity_reason == engine_reason else "corrected")
            record_screening(session, asset, dormancy_status=dormancy_status, rights_status=rights_status,
                             know_how_holder=know_how_holder, inactivity_reason=inactivity_reason,
                             reason_source=source, checked_by=principal.name, note=note)
            return "TTO check saved."
        return _run(asset_id, "screen", fn)

    @app.post("/asset/{asset_id}/flow/advance")
    def flow_advance(asset_id: str, note: str = Form("")):
        from ..workflow import STAGE_LABELS, advance, get_stage

        principal = principal_fn()
        session = session_factory()
        try:
            stage = get_stage(session, uuid.UUID(asset_id))
        finally:
            session.close()

        def fn(session, asset, principal):
            nxt = advance(session, asset, actor=principal.name, note=note or None)
            return f"Moved to {STAGE_LABELS[nxt]}."
        return _run(asset_id, STEP_PERMISSION.get(stage), fn)

    @app.post("/asset/{asset_id}/flow/exclude")
    def flow_exclude(asset_id: str, note: str = Form("")):
        from ..workflow import exclude

        def fn(session, asset, principal):
            exclude(session, asset, actor=principal.name, note=note or None)
            return "Taken out of the pipeline (not dormant)."
        return _run(asset_id, "screen", fn)

    @app.post("/asset/{asset_id}/flow/match")
    def flow_match(asset_id: str):
        from ..config import load_needs_config
        from ..matching import get_need_hypotheses, run_matching

        def fn(session, asset, principal):
            run_matching(session, asset, cfg=load_needs_config(f"{cfgs['config_dir']}/needs.yaml"))
            n = len(get_need_hypotheses(session, asset.id))
            return f"Adopter lists refreshed: {n} named adopter(s)." if n else \
                "No adopter matched — enrich the relationship graph or sharpen the applications."
        return _run(asset_id, "match", fn)

    @app.post("/asset/{asset_id}/flow/fit")
    def flow_fit(asset_id: str, company_id: str = Form(...), adopter_role: str = Form(...),
                 outcome: str = Form(...), interview_date: str = Form(""), interviewee_role: str = Form(""),
                 problem: str = Form(""), current_alternative: str = Form(""), consequence: str = Form(""),
                 performance_required: str = Form(""), decision_maker: str = Form(""),
                 why_asset_fits: str = Form(""), technical_gaps: str = Form(""),
                 company_confirmed: str = Form(""), can_trial: str = Form(""), can_buy: str = Form(""),
                 can_license: str = Form(""), note: str = Form("")):
        from ..db.models import NeedOutcome
        from ..fit import missing_for_gate, record_fit

        def fn(session, asset, principal):
            v = record_fit(
                session, asset, company_id=uuid.UUID(company_id), adopter_role=adopter_role,
                outcome=NeedOutcome[outcome], validated_by=principal.name,
                interview_date=_parse_date(interview_date), interviewee_role=interviewee_role,
                problem=problem, current_alternative=current_alternative, consequence=consequence,
                performance_required=performance_required, decision_maker=decision_maker,
                why_asset_fits=why_asset_fits, technical_gaps=technical_gaps,
                company_confirmed=bool(_yes(company_confirmed)), can_trial=_yes(can_trial),
                can_buy=_yes(can_buy), can_license=_yes(can_license), note=note,
            )
            missing = missing_for_gate(v)
            return "Fit record saved — it passes the fit gate." if not missing else \
                "Fit record saved. Still missing for the gate: " + "; ".join(missing)
        return _run(asset_id, "validate", fn)

    @app.post("/asset/{asset_id}/flow/trl")
    def flow_trl(asset_id: str, band: str = Form(...), prototype: str = Form(""),
                 real_case_tested: str = Form(""), simulation_only: str = Form(""), note: str = Form("")):
        from ..validation import record_trl_check, validate_band

        def fn(session, asset, principal):
            validate_band(band, cfgs["trl"])
            record_trl_check(session, asset, trl_band=band, recorded_by=principal.name, note=note or None,
                             evidence={"prototype": bool(_yes(prototype)),
                                       "real_case_tested": bool(_yes(real_case_tested)),
                                       "simulation_only": bool(_yes(simulation_only))})
            return f"Inventor TRL band {band} recorded."
        return _run(asset_id, "record_trl", fn)

    @app.post("/asset/{asset_id}/flow/park")
    def flow_park(asset_id: str, kind: str = Form("park"), reason: str = Form(""),
                  condition: str = Form(""), review_date: str = Form(""), evidence: str = Form("")):
        from ..workflow import park

        def fn(session, asset, principal):
            park(session, asset, kind=kind, reason=reason, condition=condition, evidence=evidence,
                 review_date=_parse_date(review_date), created_by=principal.name, owner=principal.name)
            return "Parked with a condition for reconsideration." if kind == "park" else "Added to the watch list."
        return _run(asset_id, "validate", fn)

    @app.post("/asset/{asset_id}/flow/committee")
    def flow_committee(asset_id: str, path: str = Form(...), sprint_lead: str = Form(""),
                       rationale: str = Form(""), condition: str = Form(""), approved_by: str = Form("")):
        from ..routing import MATRIX, PATH_LABELS
        from ..workflow import committee_decide

        cell = {v: k for k, v in MATRIX.items()}.get(path, (None, None))

        def fn(session, asset, principal):
            committee_decide(session, asset, path=path, decided_by=principal.name, trl_cfg=cfgs["trl"],
                             sprint_lead=sprint_lead, rationale=rationale, vehicle=cell[0],
                             readiness=cell[1], park_condition=condition, approved_by=approved_by)
            return f"Committee decision recorded: {PATH_LABELS.get(path, path)}."
        return _run(asset_id, "decide", fn)

    @app.post("/asset/{asset_id}/flow/send-back")
    def flow_send_back(asset_id: str, to: str = Form("validate"), note: str = Form("")):
        from ..workflow import STAGE_LABELS, send_back

        def fn(session, asset, principal):
            send_back(session, asset, to, actor=principal.name, note=note)
            return f"Sent back to {STAGE_LABELS[to]}."
        return _run(asset_id, "decide", fn)

    @app.post("/asset/{asset_id}/flow/sprint")
    def flow_sprint(asset_id: str, action: str = Form(...), note: str = Form(""), output: str = Form("")):
        from ..workflow import sprint_pass_gate, sprint_stop

        def fn(session, asset, principal):
            if action == "pass":
                sprint_pass_gate(session, asset, by=principal.name, note=note or None, output=output or None)
                return "Gate passed."
            sprint_stop(session, asset, by=principal.name, note=note, reroute=(action == "reroute"))
            return "Sprint re-routed to the committee." if action == "reroute" else "Sprint stopped; asset parked."
        return _run(asset_id, "run_sprint", fn)

    @app.post("/asset/{asset_id}/flow/reopen")
    def flow_reopen(asset_id: str, new_evidence: str = Form("")):
        from ..workflow import reopen

        def fn(session, asset, principal):
            reopen(session, asset, actor=principal.name, new_evidence=new_evidence)
            return "Reopened at the fit gate on new evidence."
        return _run(asset_id, "validate", fn)

    # -- new IP: the light track ----------------------------------------------
    @app.post("/asset/{asset_id}/flow/new-ip")
    def flow_new_ip(asset_id: str, trigger: str = Form(...), deadline: str = Form(""), owner: str = Form("")):
        from ..workflow import TRIGGERS, start_new_ip

        def fn(session, asset, principal):
            start_new_ip(session, asset, trigger=trigger, actor=principal.name,
                         deadline=_parse_date(deadline), owner=owner or None)
            return f"On the new-IP track: {TRIGGERS[trigger].split(' — ')[0].lower()}. Prepare the day-zero brief."
        return _run(asset_id, "validate", fn)

    @app.post("/asset/{asset_id}/flow/filing")
    def flow_filing(asset_id: str, decision: str = Form(...), territories: str = Form(""),
                    scope_note: str = Form(""), early_adopters: str = Form(""), rationale: str = Form("")):
        from ..workflow import FILING_DECISIONS, record_filing

        def fn(session, asset, principal):
            record_filing(session, asset, decision=decision, decided_by=principal.name, territories=territories,
                          scope_note=scope_note, early_adopters=early_adopters, rationale=rationale)
            return f"Filing decision recorded: {FILING_DECISIONS[decision]}."
        return _run(asset_id, "file", fn)

    @app.post("/asset/{asset_id}/flow/owner")
    def flow_owner(asset_id: str, owner: str = Form(""), next_step: str = Form(""), deadline: str = Form("")):
        from ..workflow import set_owner

        def fn(session, asset, principal):
            set_owner(session, asset, owner=owner, next_step=next_step, deadline=_parse_date(deadline))
            return "Owner and next step saved."
        return _run(asset_id, "validate", fn)

    # -- Step 3: follow up an adopter that has not answered ---------------------
    @app.post("/asset/{asset_id}/flow/follow-up")
    def flow_follow_up(asset_id: str, company_id: str = Form(...), channel: str = Form("email"),
                       reply_by: str = Form(""), note: str = Form("")):
        from ..followup import record_follow_up
        from ..worklist import load_worklist_config

        def fn(session, asset, principal):
            try:
                cid = uuid.UUID(company_id)
            except ValueError:
                raise ValueError("unknown company")
            row = record_follow_up(session, asset, company_id=cid, channel=channel, sent_by=principal.name,
                                   today=date.today(), reply_by=_parse_date(reply_by), note=note,
                                   cfg=load_worklist_config(f"{cfgs['config_dir']}/worklist.yaml"))
            return (f"Follow-up to {row.company.name} recorded — reply expected by "
                    f"{row.reply_by.isoformat()}. It is now the asset's next date.")
        return _run(asset_id, "validate", fn)

    # -- Layer 2: "I know this company" ------------------------------------------
    @app.post("/asset/{asset_id}/flow/tie")
    def flow_tie(asset_id: str, company: str = Form(""), track: str = Form(""), how_known: str = Form(""),
                 type: str = Form("other"), topic: str = Form(""), since: str = Form(""),
                 country: str = Form(""), sector: str = Form(""), registry_id: str = Form("")):
        from ..graph.tacit import load_tacit_config, report_tie
        from ..workflow import get_stage

        def fn(session, asset, principal):
            rel, hyp = report_tie(
                session, asset, stage=get_stage(session, asset.id), company=company, track=track,
                how_known=how_known, by=principal.name, type=type, topic=topic, since=since or None,
                country=country, sector=sector, registry_id=registry_id,
                cfg=load_tacit_config(f"{cfgs['config_dir']}/tacit.yaml"))
            listed = "added to the adopter lists as a lead to test" if hyp else "already on the adopter list"
            return (f"Thanks — {rel.company.name} recorded as a tie you know (layer 2, to verify), "
                    f"{listed}.")
        return _run(asset_id, "report_tie", fn, anchor="companies")

    @app.post("/asset/{asset_id}/flow/tie/{rel_id}/verify")
    def flow_tie_verify(asset_id: str, rel_id: str):
        from ..db.models import Relationship
        from ..graph.tacit import verify_tie

        def fn(session, asset, principal):
            try:
                rel = session.get(Relationship, uuid.UUID(rel_id))
            except ValueError:
                rel = None
            if rel is None or rel.asset_id != asset.id:
                raise ValueError("unknown tie")
            verify_tie(session, rel, by=principal.name)
            return f"Tie with {rel.company.name} verified."
        return _run(asset_id, "verify_tie", fn, anchor="companies")

    # -- asset dossier (T25) --------------------------------------------------------
    def _dossier_settings() -> dict:
        from ..config import _read_yaml

        try:
            return dict(_read_yaml(f"{cfgs['config_dir']}/dossier.yaml") or {})
        except Exception:  # noqa: BLE001 - defaults below
            return {}

    def _read_into_facts(session, doc) -> str:
        """Read a stored document with the LLM; a missing key or a failure never loses the document."""
        from ..enrichment.dossier import DossierError, mark_unread, read_document
        from .adding import document_llm

        if not doc.text.strip():
            return "no text could be read from the file (a scanned image?) — there is nothing to quote from"
        llm, why = document_llm(cfgs["config_dir"], gov)
        if llm is None:
            mark_unread(doc, "not_read", f"not read — {why}")
            return f"not read by the Engine: {why}. You can add facts by hand, each with its quote."
        st = _dossier_settings()
        try:
            res = read_document(session, doc, llm, max_chars=int(st.get("max_chars", 30000)),
                                max_facts=int(st.get("max_facts", 40)))
        except Exception as exc:  # noqa: BLE001 - provider/network/model errors keep the document
            session.rollback()
            mark_unread(doc, "failed", f"reading failed: {exc}")
            return f"the Engine could not read it ({exc}); you can retry or add facts by hand."
        dropped = f"; dropped: {'; '.join(res.dropped[:5])}" if res.dropped else ""
        return f"the Engine kept {len(res.kept)} quoted fact(s){dropped}."

    def _doc(session, asset, doc_id: str, principal):
        from ..db.models import AssetDocument
        from ..enrichment.dossier import may_see

        try:
            doc = session.get(AssetDocument, uuid.UUID(doc_id))
        except ValueError:
            doc = None
        if doc is None or doc.asset_id != asset.id or not may_see(doc, principal, lambda p, perm: _can(p, perm)):
            raise ValueError("unknown document")
        return doc

    def _can(p, perm) -> bool:
        try:
            authorize(p, perm, gov)
            return True
        except AuthorizationError:
            return False

    def _date(text: str, label: str):
        text = (text or "").strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text)
        except ValueError:
            raise ValueError(f"{label}: {text!r} is not a date (YYYY-MM-DD)")

    @app.post("/asset/{asset_id}/flow/document")
    def flow_document(asset_id: str, file: UploadFile = File(...), kind: str = Form("other"),
                      title: str = Form(""), doc_date: str = Form(""), confidentiality: str = Form("internal"),
                      licence: str = Form("synthetic")):
        from ..enrichment.dossier import DOC_KINDS, add_document

        raw = file.file.read()
        filename = (file.filename or "document").rsplit("/", 1)[-1]
        limit = int(_dossier_settings().get("max_upload_mb", 20)) * 1024 * 1024

        def fn(session, asset, principal):
            if len(raw) > limit:
                raise ValueError(f"the file is larger than {limit // (1024 * 1024)} MB")
            doc = add_document(session, asset, filename=filename, raw=raw, kind=kind, title=title,
                               doc_date=_date(doc_date, "Document date"), confidentiality=confidentiality,
                               licence=licence, by=principal.name, gov=gov)
            session.commit()
            outcome = _read_into_facts(session, doc)
            session.commit()
            return f"{DOC_KINDS[kind]} “{doc.title}” added to the dossier — {outcome}"
        return _run(asset_id, "dossier", fn, anchor="dossier")

    @app.post("/asset/{asset_id}/flow/document/{doc_id}/read")
    def flow_document_read(asset_id: str, doc_id: str):
        def fn(session, asset, principal):
            doc = _doc(session, asset, doc_id, principal)
            outcome = _read_into_facts(session, doc)
            session.commit()
            return f"“{doc.title}” read again — {outcome}"
        return _run(asset_id, "dossier", fn, anchor="dossier")

    @app.post("/asset/{asset_id}/flow/document/{doc_id}/fact")
    def flow_fact(asset_id: str, doc_id: str, fact_type: str = Form(...), statement: str = Form(""),
                  quote: str = Form(""), fact_date: str = Form(""), event_type: str = Form(""),
                  company: str = Form("")):
        from ..enrichment.dossier import add_manual_fact

        def fn(session, asset, principal):
            doc = _doc(session, asset, doc_id, principal)
            add_manual_fact(session, doc, fact_type=fact_type, statement=statement, quote=quote,
                            fact_date=_date(fact_date, "Fact date"), by=principal.name,
                            event_type=event_type, company=company)
            session.commit()
            return f"Fact added to the dossier from “{doc.title}”, signed by you."
        return _run(asset_id, "dossier", fn, anchor="dossier")

    @app.post("/asset/{asset_id}/flow/fact/{fact_id}/reject")
    def flow_fact_reject(asset_id: str, fact_id: str, note: str = Form("")):
        from ..db.models import DossierFact
        from ..enrichment.dossier import reject_fact

        def fn(session, asset, principal):
            try:
                fact = session.get(DossierFact, uuid.UUID(fact_id))
            except ValueError:
                fact = None
            if fact is None or fact.asset_id != asset.id:
                raise ValueError("unknown fact")
            _doc(session, asset, str(fact.document_id), principal)  # confidentiality check
            reject_fact(session, fact, by=principal.name, note=note)
            session.commit()
            return "Fact rejected — kept as rejected so the Engine's precision can be measured."
        return _run(asset_id, "dossier", fn, anchor="dossier")

    # -- technology assessment card (T26) ---------------------------------------------
    @app.post("/asset/{asset_id}/flow/assess")
    def flow_assess(asset_id: str):
        from ..enrichment.assessment import load_assessment_config, run_assessment
        from .adding import document_llm

        def fn(session, asset, principal):
            llm, why = document_llm(cfgs["config_dir"], gov)
            if llm is None:
                raise ValueError(f"the Engine cannot read the texts: {why}. Performance, limits and missing "
                                 "evidence still come from the dossier and the record.")
            try:
                res = run_assessment(session, asset, llm,
                                     cfg=load_assessment_config(f"{cfgs['config_dir']}/assessment.yaml"))
            except ValueError:
                raise
            except Exception as exc:  # noqa: BLE001 - provider/network errors keep the old card
                raise ValueError(f"the Engine could not assess it ({exc}); the previous card is unchanged")
            session.commit()
            dropped = f" Dropped: {'; '.join(res.dropped[:5])}." if res.dropped else ""
            return f"Technology card updated — {len(res.kept)} quoted line(s) kept.{dropped}"
        return _run(asset_id, "dossier", fn, anchor="card")

    @app.post("/asset/{asset_id}/flow/assessment/{item_id}/reject")
    def flow_assessment_reject(asset_id: str, item_id: str, note: str = Form("")):
        from ..db.models import AssessmentItem
        from ..enrichment.assessment import reject_item

        def fn(session, asset, principal):
            try:
                item = session.get(AssessmentItem, uuid.UUID(item_id))
            except ValueError:
                item = None
            if item is None or item.asset_id != asset.id:
                raise ValueError("unknown line")
            if item.document_id is not None:
                _doc(session, asset, str(item.document_id), principal)  # confidentiality check
            reject_item(session, item, by=principal.name, note=note)
            session.commit()
            return "Line rejected — kept as rejected so the Engine's precision can be measured."
        return _run(asset_id, "dossier", fn, anchor="card")

    # -- opportunities with the requirement gap (T27) ------------------------------------
    def _s3_corpus() -> str | None:
        from ..config import _read_yaml

        try:
            return (_read_yaml(f"{cfgs['config_dir']}/streams.yaml").get("s3_roadmaps") or {}).get("corpus_path")
        except Exception:  # noqa: BLE001
            return None

    def _opp(session, asset, opp_id: str):
        from ..db.models import Opportunity

        try:
            opp = session.get(Opportunity, uuid.UUID(opp_id))
        except ValueError:
            opp = None
        if opp is None or opp.asset_id != asset.id:
            raise ValueError("unknown application")
        return opp

    @app.post("/asset/{asset_id}/flow/opportunities")
    def flow_opportunities(asset_id: str):
        from ..enrichment.assessment import load_assessment_config
        from ..enrichment.opportunity import run_opportunities
        from .adding import document_llm

        def fn(session, asset, principal):
            llm, why = document_llm(cfgs["config_dir"], gov)
            if llm is None:
                raise ValueError(f"the Engine cannot draft opportunities: {why}. You can still set each "
                                 "requirement by hand once the applications exist.")
            cfg = load_assessment_config(f"{cfgs['config_dir']}/assessment.yaml").get("opportunities") or {}
            try:
                res = run_opportunities(session, asset, llm, cfg=cfg, corpus_path=_s3_corpus())
            except ValueError:
                raise
            except Exception as exc:  # noqa: BLE001 - provider/network errors keep what was there
                raise ValueError(f"the Engine could not draft them ({exc}); nothing was changed")
            session.commit()
            notes = f" {'; '.join(res.notes[:4])}." if res.notes else ""
            return f"{len(res.kept)} application(s) read as opportunities.{notes}"
        return _run(asset_id, "dossier", fn, anchor="opportunities")

    @app.post("/asset/{asset_id}/flow/opportunity/{opp_id}/requirement")
    def flow_opportunity_requirement(asset_id: str, opp_id: str, metric: str = Form(""),
                                     threshold: str = Form(""), unit: str = Form(""),
                                     direction: str = Form("at_least"), statement: str = Form(""),
                                     document_id: str = Form(""), quote: str = Form(""),
                                     interview: str = Form("")):
        from ..enrichment.opportunity import set_requirement

        def fn(session, asset, principal):
            opp = _opp(session, asset, opp_id)
            doc = _doc(session, asset, document_id, principal) if document_id else None
            req = set_requirement(session, opp, metric=metric, threshold=threshold, unit=unit,
                                  direction=direction, statement=statement, by=principal.name,
                                  document=doc, quote=quote, interview=interview)
            session.commit()
            how = "sourced" if req["status"] == "sourced" else "saved as ASSUMED — to verify (no source given)"
            return f"Requirement for {opp.application} {how}, signed by you."
        return _run(asset_id, "dossier", fn, anchor="opportunities")

    @app.post("/asset/{asset_id}/flow/opportunity/{opp_id}/reject")
    def flow_opportunity_reject(asset_id: str, opp_id: str, note: str = Form("")):
        from ..enrichment.opportunity import reject_opportunity

        def fn(session, asset, principal):
            opp = _opp(session, asset, opp_id)
            reject_opportunity(session, opp, by=principal.name, note=note)
            session.commit()
            return f"{opp.application} marked not credible — the Engine will not redraft it."
        return _run(asset_id, "dossier", fn, anchor="opportunities")

    # -- company discovery beyond the graph (T28) --------------------------------------
    def _cand(session, asset, cand_id: str):
        from ..db.models import CompanyCandidate

        try:
            cand = session.get(CompanyCandidate, uuid.UUID(cand_id))
        except ValueError:
            cand = None
        if cand is None or cand.asset_id != asset.id:
            raise ValueError("unknown company")
        return cand

    @app.post("/asset/{asset_id}/flow/evaluate")
    def flow_evaluate(asset_id: str, as_of: str = Form(...), probe: str = Form("")):
        """Replay the assessment as of a past date (T31): admitted inputs only, leak-checked, stored."""
        from ..causes import load_causes_config
        from ..evaluation import evaluate
        from ..priority import load_priority_config

        created = {}

        def fn(session, asset, principal):
            try:
                cut = date.fromisoformat(as_of)
            except ValueError:
                raise ValueError("give the cut-off as a date (YYYY-MM-DD)")
            from ..replay import replay_sources

            probe_llm = None
            if probe:
                from .adding import document_llm

                probe_llm, why = document_llm(cfgs["config_dir"], gov)
                if probe_llm is None:
                    raise ValueError(f"contamination probe not run: {why}")
            run = evaluate(session, asset, as_of=cut, diagnosis_cfgs=cfgs["diagnosis"],
                           causes_cfg=load_causes_config(f"{cfgs['config_dir']}/causes.yaml"),
                           priority_cfg=load_priority_config(f"{cfgs['config_dir']}/priority.yaml"),
                           config_dir=cfgs["config_dir"], by=principal.name,
                           replay=replay_sources(cfgs["config_dir"]), probe_llm=probe_llm)
            session.commit()
            created["id"] = run.id
            return f"evaluated as of {cut.isoformat()}"

        resp = _run(asset_id, "validate", fn, anchor="priority")
        if created:
            return RedirectResponse(url=f"/asset/{asset_id}/evaluation/{created['id']}", status_code=303)
        return resp

    def _evaluation(asset_id: str, run_id: str):
        from ..db.models import EvaluationRun

        principal = principal_fn()
        try:
            authorize(principal, "view", gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        session = session_factory()
        try:
            try:
                run = session.get(EvaluationRun, uuid.UUID(run_id))
            except ValueError:
                run = None
            if run is None or str(run.asset_id) != asset_id:
                raise HTTPException(status_code=404, detail="evaluation run not found")
            asset = get_asset(session, run.asset_id)
            session.expunge_all()
            return principal, asset, run
        finally:
            session.close()

    @app.get("/asset/{asset_id}/evaluation/{run_id}.json")
    def evaluation_json(asset_id: str, run_id: str):
        from ..evaluation import manifest_json

        _, _, run = _evaluation(asset_id, run_id)
        return Response(manifest_json(run), media_type="application/json", headers={
            "Content-Disposition": f'attachment; filename="forge-evaluation-{run.as_of.isoformat()}-{run_id[:8]}.json"'})

    @app.get("/asset/{asset_id}/evaluation/{run_id}", response_class=HTMLResponse)
    def evaluation_page(request: Request, asset_id: str, run_id: str):
        principal, asset, run = _evaluation(asset_id, run_id)
        return templates.TemplateResponse(request, "evaluation.html", {
            "asset": asset, "run": run, "principal": principal, "mode": gov.mode, "nav": "portfolio"})

    @app.post("/asset/{asset_id}/flow/discover")
    def flow_discover(asset_id: str):
        from ..matching.discovery import discover, load_discovery_config

        def fn(session, asset, principal):
            index, client, markers = discovery_sources(cfgs['config_dir'])
            rep = discover(session, asset, cfg=load_discovery_config(f"{cfgs['config_dir']}/discovery.yaml"),
                           cordis_index=index, epo_client=client, entity_markers=markers)
            session.commit()
            notes = f" ({'; '.join(rep.notes)})" if rep.notes else ""
            return (f"{rep.found} compan(ies) found in public sources, {rep.known} already in the graph — "
                    f"leads to check, not needs{notes}.")
        return _run(asset_id, "match", fn, anchor="discovery")

    @app.post("/asset/{asset_id}/flow/candidate/{cand_id}/promote")
    def flow_candidate_promote(asset_id: str, cand_id: str, role: str = Form("")):
        from ..matching.discovery import load_discovery_config, promote

        def fn(session, asset, principal):
            cand = _cand(session, asset, cand_id)
            hyp = promote(session, cand, asset, role=role, by=principal.name,
                          cfg=load_discovery_config(f"{cfgs['config_dir']}/discovery.yaml"))
            session.commit()
            where = "added to the adopter list as a lead to test" if hyp else "already on that adopter list"
            return f"{cand.name} {where}."
        return _run(asset_id, "match", fn, anchor="discovery")

    @app.post("/asset/{asset_id}/flow/candidate/{cand_id}/dismiss")
    def flow_candidate_dismiss(asset_id: str, cand_id: str, note: str = Form("")):
        from ..matching.discovery import dismiss

        def fn(session, asset, principal):
            cand = _cand(session, asset, cand_id)
            dismiss(session, cand, by=principal.name, note=note)
            session.commit()
            return f"{cand.name} dismissed — it will not be proposed again for this asset."
        return _run(asset_id, "match", fn, anchor="discovery")

    # -- renewal ----------------------------------------------------------------
    @app.post("/asset/{asset_id}/flow/renewal")
    def flow_renewal(asset_id: str, due_on: str = Form(...), decision: str = Form(...),
                     rationale: str = Form(""), approved_by: str = Form(""), back: str = Form("")):
        from ..renewal import DECISIONS, decide_renewal, load_renewal_config, renewal_brief

        def fn(session, asset, principal):
            due = _parse_date(due_on)
            if due is None:
                raise ValueError("invalid renewal deadline")
            brief = renewal_brief(session, asset, today=date.today(),
                                  cfg=load_renewal_config(f"{cfgs['config_dir']}/renewal.yaml"),
                                  trl_cfg=cfgs["trl"], diagnosis_cfgs=cfgs["diagnosis"])
            decide_renewal(session, asset, due_on=due, decision=decision, decided_by=principal.name,
                           brief=brief, rationale=rationale, approved_by=approved_by or None)
            return f"{asset.title}: renewal decision for {due.isoformat()} — {DECISIONS[decision]}."
        return _run(asset_id, "renew", fn, back=back or None)
