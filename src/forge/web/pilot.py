"""Web pages of the retrospective pilot (T34).

``pilot`` (committee, TTO, admin): register cases, run calibration, freeze, run the
test group, read the report. ``pilot_expert``: give blind calls — that page shows the
case and its assessment date only, never the outcome nor the Engine's run.
"""

from __future__ import annotations

import base64
import uuid
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..governance import AuthorizationError, authorize, permissions_for


def register_pilot_routes(app: FastAPI, *, session_factory, principal_fn, gov, templates, config_dir: str,
                          diagnosis_cfgs: dict) -> None:
    from ..pilot import (
        GROUPS,
        RECOMMENDATIONS,
        PilotError,
        eval_cfgs_from,
        freeze,
        group_report,
        load_pilot_config,
        outcomes_visible,
        pilots,
        preview_cases,
        protocol_status,
        record_expert,
        register_pilot,
        run_group,
        to_markdown,
    )
    from ..usefulness import load_usefulness_config

    def role_can(role: str, perm: str) -> bool:
        try:
            return perm in permissions_for(role, gov)
        except AuthorizationError:
            return False

    templates.env.globals["role_can"] = role_can

    def _need(perm: str):
        principal = principal_fn()
        try:
            authorize(principal, perm, gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return principal

    def _get(session, pid: str):
        from ..db.models import Pilot

        try:
            p = session.get(Pilot, uuid.UUID(pid))
        except ValueError:
            p = None
        if p is None:
            raise HTTPException(status_code=404, detail="pilot not found")
        return p

    def _back(pid: str, *, note: str = "", error: str = "") -> RedirectResponse:
        q = f"?note={quote(note)}" if note else f"?error={quote(error)}" if error else ""
        return RedirectResponse(f"/pilot/{pid}{q}", status_code=303)

    @app.get("/pilots", response_class=HTMLResponse)
    def pilots_page(request: Request, error: str | None = None) -> HTMLResponse:
        principal = principal_fn()
        full, expert = role_can(principal.role, "pilot"), role_can(principal.role, "pilot_expert")
        if not (full or expert):
            raise HTTPException(status_code=403, detail="role may not see pilots")
        session = session_factory()
        try:
            rows = [(p, protocol_status(p, config_dir)) for p in pilots(session)]
            return templates.TemplateResponse(request, "pilots.html", {
                "rows": rows, "full": full, "expert": expert, "cfg": load_pilot_config(f"{config_dir}/pilot.yaml"),
                "principal": principal, "mode": gov.mode, "nav": "pilots", "error": error})
        finally:
            session.close()

    @app.post("/pilots/preview", response_class=HTMLResponse)
    async def pilots_preview(request: Request, name: str = Form(""), file: UploadFile = File(...)) -> HTMLResponse:
        principal = _need("pilot")
        raw = await file.read()
        cfg = load_pilot_config(f"{config_dir}/pilot.yaml")
        session = session_factory()
        try:
            pv = preview_cases(session, raw, cfg)
            return templates.TemplateResponse(request, "pilot_preview.html", {
                "pv": pv, "name": name, "counts": pv.counts(cfg), "raw": base64.b64encode(raw).decode(),
                "principal": principal, "mode": gov.mode, "nav": "pilots"})
        finally:
            session.close()

    @app.post("/pilots")
    def pilots_register(name: str = Form(""), raw: str = Form(""), seed: str = Form("")):
        principal = _need("pilot")
        cfg = load_pilot_config(f"{config_dir}/pilot.yaml")
        session = session_factory()
        try:
            pv = preview_cases(session, base64.b64decode(raw or ""), cfg)
            try:
                p = register_pilot(session, name=name, preview=pv, cfg=cfg, by=principal.name,
                                   config_dir=config_dir, seed=int(seed) if seed.strip().isdigit() else None)
            except PilotError as exc:
                return RedirectResponse("/pilots?error=" + quote(str(exc)), status_code=303)
            return _back(str(p.id), note="registered: the split and the configuration are recorded")
        finally:
            session.close()

    @app.get("/pilot/{pid}", response_class=HTMLResponse)
    def pilot_page(request: Request, pid: str, note: str | None = None, error: str | None = None) -> HTMLResponse:
        principal = _need("pilot")
        cfg = load_pilot_config(f"{config_dir}/pilot.yaml")
        ucfg = load_usefulness_config(f"{config_dir}/usefulness.yaml")
        session = session_factory()
        try:
            p = _get(session, pid)
            return templates.TemplateResponse(request, "pilot.html", {
                "p": p, "st": protocol_status(p, config_dir), "reports": [group_report(p, g, cfg, ucfg) for g in GROUPS],
                "visible": {g: outcomes_visible(p, g) for g in GROUPS}, "principal": principal, "mode": gov.mode,
                "nav": "pilots", "note": note, "error": error})
        finally:
            session.close()

    @app.get("/pilot/{pid}/report.md")
    def pilot_md(pid: str) -> Response:
        _need("pilot")
        cfg = load_pilot_config(f"{config_dir}/pilot.yaml")
        ucfg = load_usefulness_config(f"{config_dir}/usefulness.yaml")
        session = session_factory()
        try:
            p = _get(session, pid)
            md = to_markdown(p, [group_report(p, g, cfg, ucfg) for g in GROUPS], protocol_status(p, config_dir))
            return Response(md, media_type="text/markdown; charset=utf-8",
                            headers={"Content-Disposition": 'attachment; filename="forge-pilot-report.md"'})
        finally:
            session.close()

    @app.post("/pilot/{pid}/freeze")
    def pilot_freeze(pid: str):
        principal = _need("pilot")
        session = session_factory()
        try:
            p = _get(session, pid)
            try:
                freeze(session, p, by=principal.name, config_dir=config_dir)
            except PilotError as exc:
                return _back(pid, error=str(exc))
            return _back(pid, note="configuration frozen: the test group may now run once")
        finally:
            session.close()

    @app.post("/pilot/{pid}/run")
    def pilot_run(pid: str, group: str = Form("calibration"), probe: str = Form("")):
        principal = _need("pilot")
        from ..replay import replay_sources

        probe_llm = None
        if probe:
            from .adding import document_llm

            probe_llm, why = document_llm(config_dir, gov)
            if probe_llm is None:
                return _back(pid, error=f"contamination probe not run: {why}")
        session = session_factory()
        try:
            p = _get(session, pid)
            try:
                res = run_group(session, p, group, by=principal.name, eval_cfgs=eval_cfgs_from(config_dir, diagnosis_cfgs),
                                config_dir=config_dir, replay=replay_sources(config_dir), probe_llm=probe_llm)
            except PilotError as exc:
                return _back(pid, error=str(exc))
            return _back(pid, note=f"{group}: {res['ran']} run, {res['failed']} failed, {res['skipped']} already run")
        finally:
            session.close()

    # -- blind expert ----------------------------------------------------------------
    @app.get("/pilot/{pid}/expert", response_class=HTMLResponse)
    def pilot_expert(request: Request, pid: str, note: str | None = None, error: str | None = None) -> HTMLResponse:
        principal = _need("pilot_expert")
        session = session_factory()
        try:
            p = _get(session, pid)
            cases = sorted(p.cases, key=lambda c: c.reference)  # no group, no outcome, no run
            return templates.TemplateResponse(request, "pilot_expert.html", {
                "p": p, "cases": cases, "recs": RECOMMENDATIONS, "principal": principal, "mode": gov.mode,
                "nav": "pilots", "note": note, "error": error})
        finally:
            session.close()

    @app.post("/pilot/{pid}/expert/{case_id}")
    def pilot_expert_save(pid: str, case_id: str, recommendation: str = Form(""), note: str = Form(""),
                          blind: str = Form("")):
        principal = _need("pilot_expert")
        from ..db.models import PilotCase

        session = session_factory()
        try:
            p = _get(session, pid)
            case = next((c for c in p.cases if str(c.id) == case_id), None)
            if case is None:
                raise HTTPException(status_code=404, detail="case not found")
            target = f"/pilot/{pid}/expert"
            try:
                record_expert(session, case, recommendation=recommendation, note=note, by=principal.name,
                              blind=bool(blind))
            except PilotError as exc:
                return RedirectResponse(f"{target}?error={quote(str(exc))}", status_code=303)
            return RedirectResponse(f"{target}?note={quote('call recorded for ' + case.reference)}", status_code=303)
        finally:
            session.close()
