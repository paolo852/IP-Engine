"""Import page: CSV export → preview (every row checked) → confirm (all or none).

Stateless: the preview page carries the file back (base64) in the confirm form,
and the confirm step re-validates it against the database as it is THEN, so a
preview that went stale can never write something different from what is shown.
"""

from __future__ import annotations

import base64
import binascii
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from ..governance import AuthorizationError, authorize
from ..importer import KINDS, ImportError_, apply, load_import_config, preview

KIND_LABELS = {
    "portfolio": "Portfolio — one row per case (patent, result, software…)",
    "relationships": "Company ties — research contracts, spin-offs, licences… (graph Layer 1)",
}


def register_import_routes(app: FastAPI, *, session_factory, principal_fn, gov, templates, config_dir: str) -> None:
    def _auth():
        principal = principal_fn()
        try:
            authorize(principal, "import_records", gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return principal

    def _licences() -> list[str]:
        return ["synthetic", "public"] if gov.mode == "development" else ["internal", "public", "synthetic"]

    def _page(request, principal, **kw):
        return templates.TemplateResponse(request, "import.html", dict(
            principal=principal, mode=gov.mode, nav="import", KINDS=KIND_LABELS, licences=_licences(), **kw))

    def _preview(session, kind, raw, filename, licence):
        if kind not in KINDS:
            raise ImportError_("choose what the file contains")
        return preview(session, kind, raw, filename=filename, licence=licence,
                       cfg=load_import_config(f"{config_dir}/import.yaml"), gov=gov)

    @app.get("/import", response_class=HTMLResponse)
    def import_form(request: Request, kind: str = "portfolio", note: str | None = None, error: str | None = None):
        return _page(request, _auth(), kind=kind, note=note, error=error, pv=None)

    @app.post("/import/preview", response_class=HTMLResponse)
    async def import_preview(request: Request, kind: str = Form(...), licence: str = Form(...),
                             file: UploadFile = File(...)):
        principal = _auth()
        raw = await file.read()
        filename = (file.filename or "export.csv").rsplit("/", 1)[-1]
        session = session_factory()
        try:
            pv = _preview(session, kind, raw, filename, licence)
        except ImportError_ as exc:
            return _page(request, principal, kind=kind, error=str(exc), pv=None)
        finally:
            session.close()
        return _page(request, principal, kind=kind, pv=pv, payload=base64.b64encode(raw).decode())

    @app.post("/import/apply")
    def import_apply(kind: str = Form(...), licence: str = Form(...), filename: str = Form(...),
                     payload: str = Form(...)):
        principal = _auth()
        try:
            raw = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=400, detail="the file did not come back intact; upload it again")
        session = session_factory()
        try:
            pv = _preview(session, kind, raw, filename, licence)  # re-checked against the store as it is now
            counts = apply(session, pv, by=principal.name)
        except ImportError_ as exc:
            return RedirectResponse(url=f"/import?kind={kind}&error={quote(str(exc))}", status_code=303)
        finally:
            session.close()
        msg = f"{filename} imported: " + ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in counts.items())
        target = "/portfolio" if kind == "portfolio" else "/import?kind=relationships"
        return RedirectResponse(url=f"{target}{'&' if '?' in target else '?'}note={quote(msg)}", status_code=303)
