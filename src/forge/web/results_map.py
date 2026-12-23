"""Web pages of the results map (T43): list, Excel, a person's answer on each candidate, the check
sample. The template for the partners' health needs is here too. Changes need ``screening``."""

from __future__ import annotations

from datetime import date
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select

from .. import health_needs as hn
from .. import results_map as rm
from .. import screening as sc
from ..db.models import ScreeningRecord, ScreeningResult
from ..governance import AuthorizationError, authorize

FILTERS = ("q", "view", "cluster", "health", "kind", "source", "country", "maturity")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def register_results_routes(app: FastAPI, *, session_factory, principal_fn, gov, templates, config_dir: str) -> None:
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

    def _filters(request: Request) -> dict:
        got = {k: (request.query_params.get(k) or "").strip()[:200] for k in FILTERS}
        got["view"] = got["view"] if got["view"] in rm.VIEWS else "open"
        return got

    @app.get("/results", response_class=HTMLResponse)
    def results_list(request: Request, page: int = 1, note: str | None = None, error: str | None = None) -> HTMLResponse:
        principal, cfg, f = _need("view"), _cfg()["map"], _filters(request)
        session = session_factory()
        try:
            stmt, size = rm.query(cfg, **f), int(cfg["page_size"])
            total = sc.count(session, stmt.with_only_columns(ScreeningResult.id))
            pages = max(1, -(-total // size))
            page = min(max(1, page), pages)
            return templates.TemplateResponse(request, "results_map.html", {
                "rows": list(session.scalars(rm.ordered(stmt).limit(size).offset((page - 1) * size))),
                "total": total, "page": page, "pages": pages, "f": f, "cfg": cfg, "rm": rm, "clusters": rm.cluster_labels(cfg),
                "ov": rm.overview(session, cfg), "load": sc.last_load(session),
                "countries": sorted(session.scalars(select(func.distinct(func.jsonb_array_elements_text(ScreeningRecord.countries))))),
                "sample": rm.sample_report(session, cfg) if f["view"] == "sample" else None,
                "qs": urlencode({k: v for k, v in f.items() if v}), "can_edit": _may(principal),
                "principal": principal, "mode": gov.mode, "nav": "results", "today": date.today(), "note": note, "error": error})
        finally:
            session.close()

    @app.get("/results.xlsx")
    def results_excel(request: Request) -> Response:
        _need("view")
        cfg, f, session = _cfg(), _filters(request), session_factory()
        try:
            picked = ", ".join(f"{k}: {v}" for k, v in f.items() if v and (k, v) != ("view", "open"))
            body = rm.to_excel(session, rm.query(cfg["map"], **f), cfg["map"], owner_types=cfg["set_aside"]["owner_types"],
                               note=f"Filters: {picked}." if picked else "")
        finally:
            session.close()
        return Response(body, media_type=XLSX, headers={"Content-Disposition": 'attachment; filename="results-map.xlsx"'})

    @app.get("/health-needs-template.xlsx")
    def needs_template() -> Response:
        _need("view")
        return Response(hn.build_template(hn.load_needs_config(f"{config_dir}/health_needs.yaml")), media_type=XLSX,
                        headers={"Content-Disposition": 'attachment; filename="health-needs-template.xlsx"'})

    def _do(work, back: str):
        """Run one change, then go back with a note or the reason it was refused."""
        session = session_factory()
        try:
            try:
                to, note = work(session)
                session.commit()
                return RedirectResponse(f"{to}{'&' if '?' in to else '?'}note={quote(note)}", status_code=303)
            except sc.ScreeningError as exc:
                session.rollback()
                return RedirectResponse(f"{back}{'&' if '?' in back else '?'}error={quote(str(exc))}", status_code=303)
        finally:
            session.close()

    @app.post("/results/sample")
    def results_sample():
        _need("screening")
        return _do(lambda s: ("/results?view=sample", f"{rm.draw_sample(s, _cfg()['map'])} results drawn at random."), "/results?view=sample")

    @app.post("/results/{pid}/add")
    def results_add(pid: str, name: str = Form(""), kind: str = Form(""), url: str = Form("")):
        principal = _need("screening")

        def work(session):
            rec = session.scalars(select(ScreeningRecord).where(ScreeningRecord.project_id == pid)).first()
            if rec is None:
                raise HTTPException(status_code=404, detail="project not found in the screening")
            rm.add_by_hand(session, rec, _cfg()["map"], by=principal.name, name=name, kind=kind, url=url)
            return f"/screening/{rec.project_id}", "Result added."

        return _do(work, f"/screening/{quote(pid)}")

    @app.post("/results/{pid}/{key}/review")
    def results_review(pid: str, key: str, verdict: str = Form(""), reason: str = Form(""), name: str = Form("")):
        principal = _need("screening")

        def work(session):
            res = session.scalars(select(ScreeningResult).join(ScreeningResult.record).where(
                ScreeningRecord.project_id == pid, ScreeningResult.key == key)).first()
            if res is None:
                raise HTTPException(status_code=404, detail="result not found")
            rm.review(session, res, _cfg()["map"], by=principal.name, verdict=verdict, reason=reason, name=name)
            if res.sample:
                nxt = session.scalars(rm.ordered(rm.query(_cfg()["map"], view="sample").where(ScreeningResult.verdict.is_(None))).limit(1)).first()
                if nxt:
                    return f"/screening/{nxt.record.project_id}?result={nxt.key}", "Saved. This is the next one in the check sample."
                return "/results?view=sample", "Saved. The check sample is complete."
            return f"/screening/{res.record.project_id}", "Answer saved."

        return _do(work, f"/screening/{quote(pid)}")
