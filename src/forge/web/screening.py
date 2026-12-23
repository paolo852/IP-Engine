"""Web pages of the bulk screening (T41): list with funnel and filters, Result Card, triage,
audit sample, CSV. Reading needs ``view``; every change needs ``screening``."""

from __future__ import annotations

from urllib.parse import quote, urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select

from .. import results_map as rm
from .. import screening as sc
from .. import screening_listings as sl
from ..connectors.http import HttpError, UrllibTransport
from ..db.models import ScreeningRecord
from ..governance import AuthorizationError, GovernanceError, authorize

FILTERS = ("q", "view", "programme", "result_type", "level", "country", "route")
VIEWS = {"candidates": "To screen: all", "todo": "To screen: not reviewed", "outputs": "With a delivered output",
         "listed": "On an EU platform", "keep": "Kept",
         "doubt": "Needs more information", "exclude": "Excluded", "audit": "Audit sample", "aside": "Set aside by the rules",
         "all": "Everything in health"}


def register_screening_routes(app: FastAPI, *, session_factory, principal_fn, gov, templates, config_dir: str,
                              transport=None) -> None:
    def _cfg() -> dict:
        return sc.load_screening_config(f"{config_dir}/screening.yaml")

    def _need(perm: str):
        principal = principal_fn()
        try:
            authorize(principal, perm, gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return principal

    def _may(principal) -> bool:
        try:
            authorize(principal, "screening", gov)
            return True
        except AuthorizationError:
            return False

    def _get(session, pid: str) -> ScreeningRecord:
        rec = session.scalars(select(ScreeningRecord).where(ScreeningRecord.project_id == pid)).first()
        if rec is None:
            raise HTTPException(status_code=404, detail="project not found in the screening")
        return rec

    def _filters(request: Request) -> dict:
        got = {k: (request.query_params.get(k) or "").strip()[:200] for k in FILTERS}
        got["view"] = got["view"] if got["view"] in VIEWS else "candidates"
        return got

    def _ordered(cfg, f):
        return sc.query(cfg, **f).order_by(ScreeningRecord.end_date.desc().nulls_last(), ScreeningRecord.project_id)

    @app.get("/screening", response_class=HTMLResponse)
    def screening_list(request: Request, page: int = 1, note: str | None = None, error: str | None = None) -> HTMLResponse:
        principal, cfg, f = _need("view"), _cfg(), _filters(request)
        session = session_factory()
        try:
            size = int(cfg.get("page_size", 50))
            total = sc.count(session, sc.query(cfg, **f))
            pages = max(1, -(-total // size))
            page = min(max(1, page), pages)
            rows = list(session.scalars(_ordered(cfg, f).limit(size).offset((page - 1) * size)))
            countries = sorted(session.scalars(select(func.distinct(func.jsonb_array_elements_text(ScreeningRecord.countries)))))
            return templates.TemplateResponse(request, "screening_list.html", {
                "rows": rows, "total": total, "page": page, "pages": pages, "f": f, "cfg": cfg, "views": VIEWS, "sc": sc,
                "funnel": sc.funnel(session, cfg), "load": sc.last_load(session), "countries": countries,
                "platforms_at": sl.checked_at(session),
                "audit": sc.audit_report(session, cfg) if f["view"] == "audit" else None,
                "qs": urlencode({k: v for k, v in f.items() if v}), "can_edit": _may(principal),
                "principal": principal, "mode": gov.mode, "nav": "screening", "note": note, "error": error})
        finally:
            session.close()

    @app.get("/screening.csv")
    def screening_csv(request: Request) -> Response:
        _need("view")
        cfg, session = _cfg(), session_factory()
        try:
            body = sc.to_csv(session.scalars(_ordered(cfg, _filters(request)).execution_options(yield_per=200)), cfg)
        finally:
            session.close()
        return Response("\ufeff" + body, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="screening.csv"'})

    @app.post("/screening/audit")
    def screening_audit():
        _need("screening")
        session = session_factory()
        try:
            try:
                n = sc.draw_audit(session, _cfg())
                session.commit()
            except sc.ScreeningError as exc:
                return RedirectResponse("/screening?view=audit&error=" + quote(str(exc)), status_code=303)
            return RedirectResponse("/screening?view=audit&note=" + quote(f"{n} projects drawn at random."), status_code=303)
        finally:
            session.close()

    @app.post("/screening/platforms")
    def screening_platforms():
        _need("screening")
        session = session_factory()
        try:
            try:
                got = sl.update_listings(session, _cfg(), transport or UrllibTransport())
                session.commit()
            except sc.ScreeningError as exc:
                session.rollback()
                return RedirectResponse("/screening?error=" + quote(str(exc)), status_code=303)
            say = f"{got['published']} published results read: {got['matched']} of the health projects have at least one."
            return RedirectResponse("/screening?view=listed&note=" + quote(say), status_code=303)
        finally:
            session.close()

    @app.get("/screening/{pid}", response_class=HTMLResponse)
    def screening_card(request: Request, pid: str, result: str = "", note: str | None = None, error: str | None = None) -> HTMLResponse:
        principal, cfg = _need("view"), _cfg()
        session = session_factory()
        try:
            rec = _get(session, pid)
            nxt = None
            if rec.audit_batch:
                nxt = session.scalars(sc.query(cfg, view="audit").where(ScreeningRecord.triage.is_(None),
                                                                        ScreeningRecord.id != rec.id).limit(1)).first()
            return templates.TemplateResponse(request, "screening_card.html", {
                "r": rec, "c": rec.card, "cfg": cfg, "sc": sc, "m": cfg["map"], "rm": rm, "focus": result, "next": nxt, "can_edit": _may(principal), "principal": principal,
                "mode": gov.mode, "nav": "results" if rec.scope == "cross" else "screening", "note": note, "error": error})
        finally:
            session.close()

    @app.post("/screening/{pid}/{action}")
    async def screening_act(request: Request, pid: str, action: str):
        principal = _need("screening")
        if action not in ("read", "review", "promote", "page", "unpage"):
            raise HTTPException(status_code=404)
        form = {k: str(v) for k, v in (await request.form()).items()}
        cfg = _cfg()

        def work() -> str:
            session = session_factory()
            try:
                rec = _get(session, pid)
                try:
                    if action == "read":
                        changed = sc.read_summary(session, rec, cfg, transport or UrllibTransport(), by=principal.name)
                        note = f"Public summary read: {changed}."
                    elif action == "page":
                        new = sl.add_link(session, rec, cfg, by=principal.name, url=form.get("url", ""))
                        note = "Page added." if new else "This page was already there."
                    elif action == "unpage":
                        sl.remove_link(session, rec, cfg, by=principal.name, url=form.get("url", ""))
                        note = "Page removed."
                    elif action == "promote":
                        return f"/asset/{sc.promote(session, rec, by=principal.name, gov=gov).id}"
                    else:
                        keys = ("triage", "reason", "route", "next_action", "note", "person_type", "person_level", "link")
                        sc.review(session, rec, cfg, by=principal.name, **{k: form.get(k, "") for k in keys})
                        note = "Triage saved."
                    session.commit()
                except HttpError:
                    session.rollback()
                    return f"/screening/{pid}?error=" + quote("CORDIS cannot be reached now: try again later")
                except (sc.ScreeningError, GovernanceError) as exc:
                    session.rollback()
                    return f"/screening/{pid}?error=" + quote(str(exc))
                return f"/screening/{pid}?note=" + quote(note)
            finally:
                session.close()

        return RedirectResponse(await run_in_threadpool(work), status_code=303)
