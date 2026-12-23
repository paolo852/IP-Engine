"""FastAPI application factory for the FORGE demo UI.

Reads from the FORGE store via the existing repository/read-model functions and
writes only committee decisions/outcomes (humans decide). RBAC is enforced with
the same governance policy as the CLI. The acting principal is the signed-in
account (auth.mode: accounts, T33) or, in the public demo (auth.mode: demo),
FORGE_USER/FORGE_ROLE; write routes require the matching permission.
"""

from __future__ import annotations

import os
import uuid
from datetime import date
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response, JSONResponse
from fastapi.templating import Jinja2Templates

from ..config import (
    load_dormancy_config,
    load_governance_config,
    load_organisation_config,
    load_scoring_config,
)
from ..db.base import create_db_engine, get_database_url, make_session_factory
from ..db.models import Asset, AssetType, DecisionType, Licence, OutcomeType, Source
from ..documents import DocumentError, parse_document
from ..dormancy import assess_asset
from ..governance import (
    AuthorizationError,
    DataProtectionError,
    GovernanceError,
    Principal,
    authorize,
    permissions_for,
)
from ..output.decisions import capture_decision, capture_outcome, dashboard
from ..repository import (
    AssetBundle,
    GroundingError,
    ProvenanceEntry,
    delete_asset,
    get_asset,
    get_evidence,
    get_profile,
    get_score,
    get_synthesis,
    latest_decision,
    latest_outcome,
    save_asset,
)

_TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _env_principal() -> Principal:
    """Demo mode only: the acting user from FORGE_USER/FORGE_ROLE, read per request."""
    return Principal(
        name=os.environ.get("FORGE_USER", "demo"),
        role=os.environ.get("FORGE_ROLE", "admin"),
    )


def create_app(
    *,
    session_factory=None,
    governance_path: str | None = None,
    config_dir: str = "config",
) -> FastAPI:
    """Build the demo app. ``session_factory`` is injectable for tests."""
    app = FastAPI(title="FORGE Mining Engine — demo")

    if session_factory is None:
        session_factory = make_session_factory(create_db_engine(get_database_url()))
    gov = load_governance_config(
        governance_path
        or os.environ.get("FORGE_GOVERNANCE_CONFIG", f"{config_dir}/governance.yaml")
    )
    dormancy_cfg = load_dormancy_config(f"{config_dir}/dormancy.yaml")
    org_cfg = load_organisation_config(f"{config_dir}/organisation.yaml")
    min_coverage = load_scoring_config(f"{config_dir}/scoring.yaml").min_coverage
    from ..config import load_trl_config

    trl_cfg = load_trl_config(f"{config_dir}/trl.yaml")
    from ..config import load_diagnosis_config

    diagnosis_cfgs = dict(
        cfg=load_diagnosis_config(f"{config_dir}/diagnosis.yaml"),
        trl_cfg=trl_cfg,
        dormancy_cfg=dormancy_cfg,
    )

    app.state.session_factory = session_factory
    app.state.governance = gov

    # T33: production_eu refuses to start while a code-checkable requirement is unmet.
    from ..config import load_llm_config
    from ..production import assert_can_start

    llm_path = f"{config_dir}/llm.yaml"
    assert_can_start(gov, load_llm_config(llm_path) if os.path.exists(llm_path) else None)

    from .auth_routes import SIGNED_IN, register_auth

    def _principal() -> Principal:  # noqa: F811 — the app's own: accounts mode never falls back
        if gov.auth_mode == "accounts":
            who = SIGNED_IN.get()
            if who is None:
                raise HTTPException(status_code=401, detail="sign in first")
            return who.principal
        return _env_principal()

    register_auth(app, session_factory=session_factory, gov=gov, templates=_TEMPLATES)

    def _can(principal: Principal, permission: str) -> bool:
        try:
            return permission in permissions_for(principal.role, gov)
        except AuthorizationError:
            return False

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    flow_cfgs = {"trl": trl_cfg, "gov": gov, "diagnosis": diagnosis_cfgs, "config_dir": config_dir}
    from .flow import asset_flow_context, register_flow_routes

    register_flow_routes(app, session_factory=session_factory, principal_fn=_principal,
                         gov=gov, cfgs=flow_cfgs, templates=_TEMPLATES)
    from .workspace import register_workspace_routes

    register_workspace_routes(app, session_factory=session_factory, principal_fn=_principal, gov=gov,
                              can=_can, templates=_TEMPLATES, config_dir=config_dir)

    from .importing import register_import_routes

    register_import_routes(app, session_factory=session_factory, principal_fn=_principal, gov=gov,
                           templates=_TEMPLATES, config_dir=config_dir)
    from .pilot import register_pilot_routes

    register_pilot_routes(app, session_factory=session_factory, principal_fn=_principal, gov=gov,
                          templates=_TEMPLATES, config_dir=config_dir, diagnosis_cfgs=diagnosis_cfgs)
    from .ipcheck import register_ip_routes

    register_ip_routes(app, session_factory=session_factory, principal_fn=_principal, gov=gov,
                       templates=_TEMPLATES, config_dir=config_dir)
    from .screening import register_screening_routes

    register_screening_routes(app, session_factory=session_factory, principal_fn=_principal, gov=gov,
                              templates=_TEMPLATES, config_dir=config_dir)
    from .results_map import register_results_routes

    register_results_routes(app, session_factory=session_factory, principal_fn=_principal, gov=gov,
                            templates=_TEMPLATES, config_dir=config_dir)
    from .home import register_home_routes

    register_home_routes(app, session_factory=session_factory, principal_fn=_principal, gov=gov, can=_can,
                         templates=_TEMPLATES, cfgs=flow_cfgs, min_coverage=min_coverage)

    @app.get("/board", response_class=HTMLResponse)
    def board(request: Request, note: str | None = None) -> HTMLResponse:
        """The pipeline board: every asset in its step, with the one thing to do next."""
        from ..workflow import FLOW, OFF_FLOW, STAGE_LABELS, STAGE_OWNERS, agreement_rate, pipeline

        principal = _principal()
        session = session_factory()
        try:
            lanes = pipeline(session)
            scores = {r.asset_id: r for r in dashboard(session)}
            agree, decided = agreement_rate(session)
            from datetime import date as _date

            from ..renewal import load_renewal_config, renewals_due

            today = _date.today()
            due = [(a, d, (d - today).days) for a, d in
                   renewals_due(session, today=today, cfg=load_renewal_config(f"{config_dir}/renewal.yaml"))]
        finally:
            session.close()
        overdue = sum(1 for items in lanes.values() for _, a in items if a.overdue)
        return _TEMPLATES.TemplateResponse(
            request,
            "board.html",
            {
                "lanes": lanes,
                "renewals_due": due,
                "flow": FLOW[:5],
                "off_flow": ("done",) + OFF_FLOW,
                "labels": STAGE_LABELS,
                "owners": STAGE_OWNERS,
                "scores": scores,
                "agree": agree,
                "decided": decided,
                "overdue": overdue,
                "total": sum(len(v) for v in lanes.values()),
                "principal": principal,
                "mode": gov.mode,
                "min_coverage": min_coverage,
                "can_ingest": _can(principal, "ingest"),
                "note": note,
                "nav": "board",
            },
        )

    def _report_for(asset_id: str, principal):
        from ..output.report import report_from_context

        try:
            aid = uuid.UUID(asset_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="invalid asset id")
        session = session_factory()
        try:
            asset = get_asset(session, aid)
            if asset is None:
                raise HTTPException(status_code=404, detail="asset not found")
            ctx = asset_flow_context(session, asset, principal, _can, flow_cfgs)
            return asset, report_from_context(asset, ctx)
        finally:
            session.close()

    def _run_report(asset_id: str, run_id: str):
        from ..db.models import EvaluationRun
        from ..output.report import report_from_run

        session = session_factory()
        try:
            try:
                run = session.get(EvaluationRun, uuid.UUID(run_id))
            except ValueError:
                run = None
            if run is None or str(run.asset_id) != asset_id:
                raise HTTPException(status_code=404, detail="evaluation run not found")
            asset = get_asset(session, run.asset_id)
            return asset, report_from_run(asset, run)
        finally:
            session.close()

    def _md(text: str, name: str) -> Response:
        return Response(text, media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/asset/{asset_id}/report", response_class=HTMLResponse)
    def asset_report(request: Request, asset_id: str) -> HTMLResponse:
        """FORGE Asset Assessment Report, sections A–E, as this person may see it (T31b)."""
        principal = _principal()
        asset, rep = _report_for(asset_id, principal)
        return _TEMPLATES.TemplateResponse(request, "report.html", {
            "rep": rep, "asset": asset, "md_url": f"/asset/{asset_id}/report.md", "principal": principal,
            "mode": gov.mode, "nav": "portfolio"})

    @app.get("/asset/{asset_id}/report.md")
    def asset_report_md(asset_id: str) -> Response:
        from ..output.report import to_markdown

        asset, rep = _report_for(asset_id, _principal())
        return _md(to_markdown(rep), f"forge-report-{asset_id[:8]}.md")

    @app.get("/asset/{asset_id}/evaluation/{run_id}/report", response_class=HTMLResponse)
    def run_report(request: Request, asset_id: str, run_id: str) -> HTMLResponse:
        principal = _principal()
        asset, rep = _run_report(asset_id, run_id)
        return _TEMPLATES.TemplateResponse(request, "report.html", {
            "rep": rep, "asset": asset, "md_url": f"/asset/{asset_id}/evaluation/{run_id}/report.md",
            "principal": principal, "mode": gov.mode, "nav": "portfolio"})

    @app.get("/asset/{asset_id}/evaluation/{run_id}/report.md")
    def run_report_md(asset_id: str, run_id: str) -> Response:
        from ..output.report import to_markdown

        _principal()
        asset, rep = _run_report(asset_id, run_id)
        return _md(to_markdown(rep), f"forge-report-{asset_id[:8]}-as-of.md")

    @app.get("/report/template.md")
    def report_template() -> Response:
        """The blank A–E template for a person to fill in (to compare with the Engine's)."""
        from ..output.report import blank_template

        _principal()
        return _md(blank_template(), "forge-assessment-report-template.md")

    @app.get("/priorities", response_class=HTMLResponse)
    def priorities(request: Request, capacity: int | None = None) -> HTMLResponse:
        """Portfolio shortlist (T30): given capacity N, these N — and why the next one is out."""
        from ..causes import load_causes_config
        from ..priority import load_priority_config, portfolio_priorities

        principal = _principal()
        pcfg = load_priority_config(f"{config_dir}/priority.yaml")
        cap = capacity if capacity is not None else int(pcfg.get("default_capacity", 5))
        cap = max(0, min(cap, 500))
        session = session_factory()
        try:
            sl = portfolio_priorities(session, diagnosis_cfgs=diagnosis_cfgs,
                                      causes_cfg=load_causes_config(f"{config_dir}/causes.yaml"),
                                      cfg=pcfg, capacity=cap)
            return _TEMPLATES.TemplateResponse(
                request, "priorities.html",
                {"sl": sl, "cfg": pcfg, "principal": principal, "mode": gov.mode, "nav": "priorities"},
            )
        finally:
            session.close()

    @app.get("/usefulness.json")
    def usefulness_json() -> JSONResponse:
        """T32 numbers as JSON (the same the page and the recalibration log show)."""
        from ..usefulness import usefulness_from_dir

        _principal()
        session = session_factory()
        try:
            return JSONResponse(usefulness_from_dir(session, config_dir).to_json())
        finally:
            session.close()

    @app.get("/usefulness", response_class=HTMLResponse)
    def usefulness_page(request: Request) -> HTMLResponse:
        """T32: is the Engine useful in ordinary use? Report only, from kept records."""
        from ..usefulness import usefulness_from_dir
        from ..workspace import NEED_SOURCES

        principal = _principal()
        session = session_factory()
        try:
            u = usefulness_from_dir(session, config_dir)
            return _TEMPLATES.TemplateResponse(
                request, "usefulness.html",
                {"u": u, "principal": principal, "mode": gov.mode, "nav": "usefulness",
                 "NEED_SOURCES": NEED_SOURCES})
        finally:
            session.close()

    @app.get("/diagnosis", response_class=HTMLResponse)
    def diagnosis_portfolio(request: Request) -> HTMLResponse:
        """Portfolio macro-analysis: which barriers keep the IP dormant (read-only)."""
        from ..diagnosis import portfolio_diagnosis

        principal = _principal()
        session = session_factory()
        try:
            pf = portfolio_diagnosis(session, **diagnosis_cfgs)
            from ..config import load_recalibration_config
            from ..diagnosis_validation import validate_diagnoses

            # Read-only preview of rule validation (the logged run is the CLI's).
            validation = validate_diagnoses(
                session,
                recal_cfg=load_recalibration_config(f"{config_dir}/recalibration.yaml"),
                diagnosis_cfg=diagnosis_cfgs["cfg"],
                persist=False,
            )
            from ..causes import causes_for, load_causes_config
            from ..db.models import Asset as _Asset

            causes_cfg = load_causes_config(f"{config_dir}/causes.yaml")
            cause_tally = {cid: {"label": spec["label"], "nature": spec["nature"], "indicated": 0,
                                 "contested": 0, "not_indicated": 0, "unknown": 0}
                           for cid, spec in causes_cfg["causes"].items()}
            asset_causes = {}
            for d in pf.diagnoses:
                a = session.get(_Asset, d.asset_id)
                if a is None:
                    continue
                cd = causes_for(session, a, d, causes_cfg)  # statuses only; no fact text is shown here
                asset_causes[d.asset_id] = cd
                for c in cd.causes:
                    cause_tally[c.cause][c.status] += 1
            return _TEMPLATES.TemplateResponse(
                request,
                "diagnosis.html",
                {"pf": pf, "validation": validation, "cause_tally": cause_tally, "asset_causes": asset_causes, "principal": principal, "mode": gov.mode,
                 "nav": "diagnosis"},
            )
        finally:
            session.close()

    @app.get("/new", response_class=HTMLResponse)
    def add_chooser(request: Request) -> HTMLResponse:
        """One place to add assets: EPO number, a file, a CSV export, or by hand."""
        principal = _principal()
        if not _can(principal, "ingest") and not _can(principal, "import_records"):
            raise HTTPException(status_code=403, detail="role may not add assets")
        return _TEMPLATES.TemplateResponse(request, "add.html", {
            "principal": principal, "mode": gov.mode, "nav": "new",
            "can_ingest": _can(principal, "ingest"), "can_import": _can(principal, "import_records"),
            "has_epo_key": bool(os.environ.get("FORGE_EPO_OPS_KEY")),
            "licences": [Licence.public, Licence.free, Licence.synthetic]})

    @app.get("/new/form", response_class=HTMLResponse)
    def new_asset_form(request: Request, error: str | None = None) -> HTMLResponse:
        principal = _principal()
        if not _can(principal, "ingest"):
            raise HTTPException(status_code=403, detail="role may not add assets")
        return _TEMPLATES.TemplateResponse(
            request,
            "new.html",
            {
                "principal": principal,
                "nav": "new",
                "mode": gov.mode,
                "error": error,
                "asset_types": [t for t in AssetType if t.value not in gov.restricted_asset_types],
                "licences": [Licence.public, Licence.free, Licence.synthetic],
            },
        )

    @app.post("/new")
    def create_asset(
        title: str = Form(...),
        source_locator: str = Form(...),
        licence: str = Form("public"),
        asset_type: str = Form("patent"),
        abstract: str = Form(""),
        claims_or_description: str = Form(""),
        legal_status: str = Form(""),
        fee_status: str = Form(""),
        priority_date: str = Form(""),
        filing_date: str = Form(""),
        grant_date: str = Form(""),
        inventors: str = Form(""),
        owners: str = Form(""),
    ):
        principal = _principal()
        try:
            authorize(principal, "ingest", gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

        from urllib.parse import quote

        session = session_factory()
        try:
            bundle = _bundle_from_form(
                title=title, source_locator=source_locator, licence=licence,
                asset_type=asset_type, abstract=abstract,
                claims_or_description=claims_or_description, legal_status=legal_status,
                fee_status=fee_status, priority_date=priority_date,
                filing_date=filing_date, grant_date=grant_date,
                inventors=inventors, owners=owners,
            )
            asset = save_asset(session, bundle, policy=gov)
            asset_id = asset.id
        except (DataProtectionError, GroundingError, GovernanceError, ValueError) as exc:
            session.rollback()
            session.close()
            return RedirectResponse(url=f"/new/form?error={quote(str(exc))}", status_code=303)
        except Exception as exc:  # noqa: BLE001 - surface, don't 500 into a blank page
            session.rollback()
            session.close()
            return RedirectResponse(url=f"/new/form?error={quote(f'unexpected: {exc}')}", status_code=303)

        score_note = ""
        try:
            _score_asset(session, [asset_id], config_dir)
        except Exception as exc:  # noqa: BLE001 - scoring is best-effort
            session.rollback()
            score_note = f"?note={quote(f'Saved, but scoring incomplete: {exc}')}"
        finally:
            session.close()
        return RedirectResponse(url=f"/asset/{asset_id}{score_note}", status_code=303)

    @app.get("/upload", response_class=HTMLResponse)
    def upload_form(request: Request, error: str | None = None) -> HTMLResponse:
        principal = _principal()
        if not _can(principal, "ingest"):
            raise HTTPException(status_code=403, detail="role may not add assets")
        return _TEMPLATES.TemplateResponse(
            request,
            "upload.html",
            {
                "principal": principal,
                "nav": "new",
                "mode": gov.mode,
                "error": error,
                "licences": [Licence.public, Licence.free, Licence.synthetic],
            },
        )

    from .adding import register_adding_routes

    register_adding_routes(app, session_factory=session_factory, principal_fn=_principal, gov=gov,
                           templates=_TEMPLATES, config_dir=config_dir,
                           score=lambda session, ids: _score_asset(session, ids, config_dir))

    @app.get("/ingest-epo", response_class=HTMLResponse)
    def ingest_epo_form(request: Request, error: str | None = None) -> HTMLResponse:
        principal = _principal()
        if not _can(principal, "ingest"):
            raise HTTPException(status_code=403, detail="role may not add assets")
        return _TEMPLATES.TemplateResponse(
            request,
            "ingest_epo.html",
            {
                "principal": principal,
                "nav": "new",
                "mode": gov.mode,
                "error": error,
                "has_key": bool(os.environ.get("FORGE_EPO_OPS_KEY")),
            },
        )

    @app.post("/ingest-epo")
    def ingest_epo(refs: str = Form(...)):
        principal = _principal()
        try:
            authorize(principal, "ingest", gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))

        from urllib.parse import quote

        from ..connectors.epo_ops.client import split_references

        ref_list = split_references(refs)
        if not ref_list:
            return RedirectResponse(
                url="/ingest-epo?error=" + quote("enter a patent number (e.g. EP1000000)"),
                status_code=303,
            )
        if not os.environ.get("FORGE_EPO_OPS_KEY"):
            return RedirectResponse(
                url="/ingest-epo?error="
                + quote("EPO OPS not configured: set FORGE_EPO_OPS_KEY and FORGE_EPO_OPS_SECRET"),
                status_code=303,
            )

        session = session_factory()
        try:
            from ..config import load_connectors_config
            from ..connectors.epo_ops import EpoOpsConnector, OpsClient, OpsSettings

            settings = OpsSettings.from_config(
                load_connectors_config(f"{config_dir}/connectors.yaml")
            )
            report = EpoOpsConnector(OpsClient(settings)).run(
                ref_list, session, policy=gov
            )
        except Exception as exc:  # noqa: BLE001 - surface EPO/network errors
            session.rollback()
            session.close()
            return RedirectResponse(
                url="/ingest-epo?error=" + quote(f"EPO error: {exc}"), status_code=303
            )

        if not report.saved:
            session.close()
            if report.failed:
                f = report.failed[0]
                msg = f"{f.ref} [{f.stage}]: {f.error}"
            else:
                msg = "nothing new — those patents are already ingested"
            return RedirectResponse(url="/ingest-epo?error=" + quote(msg), status_code=303)

        # Clean biblio is stored; score it (S2 citations included since the EPO key
        # is set). Best-effort scoring — the asset is kept either way.
        asset_id = report.saved[0]
        score_note = ""
        try:
            _score_asset(session, list(report.saved), config_dir)
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            score_note = f" Scoring incomplete: {exc}."
        finally:
            session.close()
        note = quote(
            f"Ingested {len(report.saved)} patent(s) from EPO OPS "
            f"(clean biblio: title, abstract, dates)." + score_note
        )
        return RedirectResponse(url=f"/asset/{asset_id}?note={note}", status_code=303)

    @app.get("/asset/{asset_id}", response_class=HTMLResponse)
    def asset_detail(request: Request, asset_id: str, note: str | None = None,
                     error: str | None = None) -> HTMLResponse:
        principal = _principal()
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
                dormancy = assess_asset(asset, dormancy_cfg, org=org_cfg)
            except ValueError:
                dormancy = None  # no ruleset for this asset type

            score = get_score(session, aid)
            # Coverage-as-signal: an evidence-poor score (too many indeterminate
            # dimensions — usually no MARKET signal found) is provisional, not a
            # reliable number, and is surfaced as "needs human review".
            low_evidence = score is None or score.ventureability is None or (
                score.coverage < min_coverage
            )
            profile = get_profile(session, aid)
            ctx = {
                "asset": asset,
                "provenance": list(asset.provenance),
                "dormancy": dormancy,
                "profile": profile,
                "synthesis": get_synthesis(session, aid),
                "score": score,
                "low_evidence": low_evidence,
                "review_reason": _review_reason(profile, low_evidence),
                "min_coverage": min_coverage,
                "evidence": get_evidence(session, aid),
                "decision": latest_decision(session, aid),
                "outcome": latest_outcome(session, aid),
                "decision_types": list(DecisionType),
                "outcome_types": list(OutcomeType),
                "principal": principal,
                "can_decide": _can(principal, "decide"),
                "can_record_outcome": _can(principal, "record_outcome"),
                "can_delete": _can(principal, "delete_asset"),
                "note": note,
            }
            ctx["error"] = error
            ctx["mode"] = gov.mode
            ctx["nav"] = "portfolio"
            ctx.update(asset_flow_context(session, asset, principal, _can, flow_cfgs))
            return _TEMPLATES.TemplateResponse(request, "asset.html", ctx)
        finally:
            session.close()

    @app.post("/asset/{asset_id}/decide")
    def decide(
        asset_id: str,
        decision: str = Form(...),
        decided_by: str = Form("committee"),
        rationale: str = Form(""),
    ) -> RedirectResponse:
        principal = _principal()
        try:
            authorize(principal, "decide", gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        if decision not in DecisionType.__members__:
            raise HTTPException(status_code=400, detail="unknown decision")

        session = session_factory()
        try:
            asset = get_asset(session, uuid.UUID(asset_id))
            if asset is None:
                raise HTTPException(status_code=404, detail="asset not found")
            score = get_score(session, asset.id)
            capture_decision(
                session,
                asset,
                decision=DecisionType[decision],
                decided_by=decided_by or principal.name,
                rationale=rationale or None,
                score=_ScoreSnapshot(score) if score else None,
            )
            # Freeze the diagnosis that informed this decision (for later rule
            # validation). Best-effort: never lose the decision over it.
            try:
                from ..causes import load_causes_config
                from ..diagnosis_validation import snapshot_diagnosis

                snapshot_diagnosis(session, asset, trigger="decision",
                                   causes_cfg=load_causes_config(f"{config_dir}/causes.yaml"),
                                   **diagnosis_cfgs)
            except Exception:  # noqa: BLE001
                session.rollback()
        finally:
            session.close()
        return RedirectResponse(url=f"/asset/{asset_id}", status_code=303)

    @app.post("/asset/{asset_id}/outcome")
    def outcome(
        asset_id: str,
        outcome: str = Form(...),
        recorded_by: str = Form("ops"),
        notes: str = Form(""),
    ) -> RedirectResponse:
        principal = _principal()
        try:
            authorize(principal, "record_outcome", gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        if outcome not in OutcomeType.__members__:
            raise HTTPException(status_code=400, detail="unknown outcome")

        session = session_factory()
        try:
            asset = get_asset(session, uuid.UUID(asset_id))
            if asset is None:
                raise HTTPException(status_code=404, detail="asset not found")
            capture_outcome(
                session,
                asset,
                outcome=OutcomeType[outcome],
                recorded_by=recorded_by or principal.name,
                notes=notes or None,
            )
        finally:
            session.close()
        return RedirectResponse(url=f"/asset/{asset_id}", status_code=303)

    @app.post("/asset/{asset_id}/delete")
    def delete(asset_id: str) -> RedirectResponse:
        principal = _principal()
        try:
            authorize(principal, "delete_asset", gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        try:
            aid = uuid.UUID(asset_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="invalid asset id")

        session = session_factory()
        try:
            removed = delete_asset(session, aid)
        finally:
            session.close()
        if not removed:
            raise HTTPException(status_code=404, detail="asset not found")
        return RedirectResponse(url="/", status_code=303)

    return app


def _review_reason(profile, low_evidence: bool) -> str | None:
    """Why an evidence-poor asset is flagged — the same distinction the pipeline's
    E2 re-query draws, derived here at read time: did the profiler produce market
    queries at all, or did genuine market terms still find little signal?

    The engine only routes to human review with a reason; it never decides (rule 7).
    """
    if not low_evidence:
        return None
    apps = (getattr(profile, "candidate_applications", None) or []) if profile else []
    has_market_terms = any((a or {}).get("industry_terms") for a in apps)
    if has_market_terms:
        return (
            "Market terms were generated and searched, but the streams still found "
            "little signal — this looks like a genuinely weak market rather than a "
            "query problem. An analyst should confirm before discarding."
        )
    return (
        "The profiler produced no market/application search terms (only the asset's "
        "technical vocabulary), so the streams searched the wrong thing. Sharpen the "
        "candidate markets and re-run before trusting any ranking."
    )


class _ScoreSnapshot:
    """Adapt a persisted AssetScore to the (value, coverage) shape capture wants."""

    def __init__(self, score) -> None:
        self.value = score.ventureability
        self.coverage = score.coverage


def _csv(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def _bundle_from_form(
    *,
    title: str,
    source_locator: str,
    licence: str,
    asset_type: str,
    abstract: str,
    claims_or_description: str,
    legal_status: str,
    fee_status: str,
    priority_date: str,
    filing_date: str,
    grant_date: str,
    inventors: str,
    owners: str,
) -> AssetBundle:
    """Build a grounded AssetBundle from the add-asset form.

    Every populated factual field is grounded to the single user-supplied source
    (a URL / reference), so the grounding rule holds; governance then decides
    whether the (asset_type, licence) is storable in the current mode.
    """
    if not title.strip():
        raise ValueError("title is required")
    if not source_locator.strip():
        raise ValueError("a source (URL or reference) is required to ground the asset")

    key_dates = {
        k: v
        for k, v in (
            ("priority_date", priority_date.strip()),
            ("filing_date", filing_date.strip()),
            ("grant_date", grant_date.strip()),
        )
        if v
    }
    asset = Asset(
        asset_type=AssetType(asset_type),
        source_layer="L1.manual",
        title=title.strip(),
        abstract=abstract.strip() or None,
        claims_or_description=claims_or_description.strip() or None,
        legal_status=legal_status.strip() or None,
        fee_status=fee_status.strip() or None,
        key_dates=key_dates or None,
        inventors=_csv(inventors) or None,
        owners=_csv(owners) or None,
    )
    source = Source(
        source_type="manual",
        licence=Licence(licence),
        locator=source_locator.strip(),
    )
    provenance = [
        ProvenanceEntry(field_name=name, source=source, note="user-entered")
        for name in asset.populated_groundable_fields()
    ]
    return AssetBundle(asset=asset, provenance=provenance)


def _bundle_from_parsed(parsed, filename: str, licence: str) -> AssetBundle:
    """Build a grounded AssetBundle from an auto-parsed uploaded document.

    The document is the source: the asset_type comes from the (explainable)
    classification, the extracted fields are grounded to the file, and governance
    decides storability for the chosen licence.
    """
    asset = Asset(
        asset_type=parsed.asset_type,
        source_layer="L1.upload",
        title=parsed.fields.get("title"),
        abstract=parsed.fields.get("abstract"),
        claims_or_description=parsed.fields.get("claims_or_description"),
    )
    source = Source(source_type="upload", licence=Licence(licence), locator=filename)
    provenance = [
        ProvenanceEntry(field_name=name, source=source, note="auto-extracted from upload")
        for name in asset.populated_groundable_fields()
    ]
    return AssetBundle(asset=asset, provenance=provenance)


def _profiling_provider(config_dir: str):
    """Use the real LLM when a key is configured, else the offline placeholder.

    The hosted LLM is what turns claims/technology statements into reframed
    problem/solution/application scenarios (still quote-grounded). Without a key,
    the offline provider only copies verbatim spans — honest, but not reframed.
    """
    from ..llm.provider import API_KEY_ENV
    from ..seed import OfflineProfilingProvider

    if os.environ.get(API_KEY_ENV) or os.environ.get("ANTHROPIC_API_KEY"):
        try:
            from ..config import load_llm_config
            from ..llm.provider import build_provider

            return build_provider(load_llm_config(f"{config_dir}/llm.yaml"))
        except Exception:  # noqa: BLE001 - fall back rather than fail the add
            return OfflineProfilingProvider()
    return OfflineProfilingProvider()


def _score_asset(session, asset_ids, config_dir: str) -> None:
    """Profile, cross-reference and score freshly-added assets.

    Runs S3/S4 always; S2 (free EPO OPS) and S1 (licensed Dealroom) activate when
    their credentials are configured, enriching the score with real patent and
    funding signals.
    """
    from ..pipeline import Pipeline, PipelineConfig
    from ..seed import build_stream_clients, build_ted_client

    config = PipelineConfig.from_files(config_dir=config_dir)
    s2_client, s1_client = build_stream_clients(config_dir)
    Pipeline(
        config,
        _profiling_provider(config_dir),
        s2_client=s2_client,
        s1_client=s1_client,
        ted_client=build_ted_client(config_dir),
    ).run(session, asset_ids)
