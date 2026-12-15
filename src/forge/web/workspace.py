"""Web layer for the Matching Workspace (Excellence §1.2.2): Needs, Capabilities
and the Match record between them. Reads need ``view``; recording needs
``workspace``; a researcher opens Capabilities (``open_capability``); a partner
company only submits Needs through its own channel (``submit_need``).
Confidential (pre-disclosure) capabilities are shown only to their owner and to
roles with ``view_confidential`` — elsewhere they appear as a redacted line.
"""

from __future__ import annotations

import uuid
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..governance import AuthorizationError, DataProtectionError, authorize


def triage_item(need):
    """A Workspace submission as a queue item, for the per-person snooze."""
    from ..worklist import WorkItem

    return WorkItem(key=f"need:{need.id}", kind="triage", actor="t2m", title=need.title,
                    subject=need.company_name or "", detail=need.problem or "", href=f"/workspace/need/{need.id}",
                    due=None, risk="none", stage=need.status)


def register_workspace_routes(app: FastAPI, *, session_factory, principal_fn, gov, can, templates,
                              config_dir: str = "config") -> None:
    from .. import workspace as ws
    from ..db.models import Company, WsCapability, WsMatch, WsNeed

    def _auth(permission: str):
        principal = principal_fn()
        try:
            authorize(principal, permission, gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return principal

    def _uuid(value: str) -> uuid.UUID:
        try:
            return uuid.UUID(value)
        except ValueError:
            raise HTTPException(status_code=404, detail="not found")

    def _go(path: str, *, note=None, error=None):
        q = f"?error={quote(error)}" if error else (f"?note={quote(note)}" if note else "")
        return RedirectResponse(url=f"{path}{q}", status_code=303)

    def _ctx(principal, **kw):
        return dict(principal=principal, mode=gov.mode, nav="workspace", STATE_LABELS=ws.STATE_LABELS,
                    NEED_SOURCES=ws.NEED_SOURCES, CAPABILITY_KINDS=ws.CAPABILITY_KINDS,
                    can={p: can(principal, p) for p in ("workspace", "open_capability", "submit_need",
                                                        "view_confidential")}, **kw)

    # -- the workspace home ----------------------------------------------------
    @app.get("/workspace", response_class=HTMLResponse)
    def workspace_home(request: Request, note: str | None = None, error: str | None = None):
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        principal = _auth("view")
        session = session_factory()
        try:
            needs = list(session.execute(select(WsNeed).order_by(WsNeed.created_at.desc())).scalars())
            caps = list(session.execute(select(WsCapability).order_by(WsCapability.created_at.desc())).scalars())
            matches = list(session.execute(
                select(WsMatch).options(selectinload(WsMatch.need), selectinload(WsMatch.capability))
                .order_by(WsMatch.updated_at.desc())).scalars())
            visible = {c.id for c in caps if ws.can_see(principal, gov, c)}
            regs = ws.registers(session)
            from datetime import date, timedelta

            from ..worklist import load_worklist_config, snoozes

            today = date.today()
            asleep = snoozes(session, principal.name, today)
            triage, snoozed = [], []
            for n in needs:
                if n.status != "draft":
                    continue
                sn = asleep.get(f"need:{n.id}")
                if sn is not None and sn.fingerprint == triage_item(n).fingerprint:
                    snoozed.append((n, sn.until))
                else:
                    triage.append(n)
            triage.sort(key=lambda n: (n.source != "partner_channel", n.created_at))  # partners first
            tab = request.query_params.get("tab", "matches")
            if tab not in ("matches", "needs", "capabilities", "registers"):
                tab = "matches"
            wcfg = load_worklist_config(f"{config_dir}/worklist.yaml")
            ctx = _ctx(
                principal, note=note, error=error, tab=tab, triage=triage, snoozed=snoozed,
                dismissed=[n for n in needs if n.status == "dismissed"],
                default_snooze=(today + timedelta(days=wcfg.default_snooze_days)).isoformat(),
                min_snooze=(today + timedelta(days=1)).isoformat(),
                drafts=[n for n in needs if n.status == "draft"],
                needs=[n for n in needs if n.status == "validated"],
                caps=[c for c in caps if c.id in visible],
                hidden_caps=sum(1 for c in caps if c.id not in visible),
                columns=[(s, [m for m in matches if m.state == s]) for s in ws.MATCH_STATES if s != "archived"],
                archived=[m for m in matches if m.state == "archived"],
                visible=visible, regs=regs, ev=ws.evaluation(session),
            )
            return templates.TemplateResponse(request, "workspace.html", ctx)
        finally:
            session.close()

    # -- Needs -----------------------------------------------------------------
    @app.get("/workspace/need/new", response_class=HTMLResponse)
    def need_form(request: Request, error: str | None = None, note: str | None = None):
        principal = principal_fn()
        if not (can(principal, "workspace") or can(principal, "submit_need")):
            raise HTTPException(status_code=403, detail=f"role {principal.role!r} may not enter Needs")
        session = session_factory()
        try:
            companies = list(session.query(Company).order_by(Company.name))
        finally:
            session.close()
        partner = not can(principal, "workspace")
        return templates.TemplateResponse(request, "ws_form.html", _ctx(
            principal, form="need", error=error, note=note, companies=companies, partner=partner))

    @app.post("/workspace/need")
    def need_create(title: str = Form(""), problem: str = Form(""), source: str = Form("interview"),
                    company_id: str = Form(""), company_name: str = Form(""), sector: str = Form(""),
                    source_ref: str = Form("")):
        principal = principal_fn()
        if can(principal, "workspace"):
            if source == "ai_draft":
                return _go("/workspace/need/new", error="AI drafts come from the Engine, not from this form")
        elif can(principal, "submit_need"):
            source = "partner_channel"  # a partner company only uses its own channel
        else:
            raise HTTPException(status_code=403, detail=f"role {principal.role!r} may not enter Needs")
        session = session_factory()
        try:
            try:
                need = ws.create_need(
                    session, title=title, problem=problem, source=source, entered_by=principal.name,
                    company_id=uuid.UUID(company_id) if company_id else None,
                    company_name=company_name, sector=sector,
                    source_ref=source_ref if source == "een_request" else None)
            except ws.WorkspaceError as exc:
                session.rollback()
                return _go("/workspace/need/new", error=str(exc))
            if not can(principal, "view"):
                return _go("/workspace/need/new", note="Thank you — your need was sent to the T2M Unit.")
            return _go(f"/workspace/need/{need.id}", note="Need recorded.")
        finally:
            session.close()

    @app.get("/workspace/need/{need_id}", response_class=HTMLResponse)
    def need_detail(request: Request, need_id: str, note: str | None = None, error: str | None = None):
        principal = _auth("view")
        session = session_factory()
        try:
            need = session.get(WsNeed, _uuid(need_id))
            if need is None:
                raise HTTPException(status_code=404, detail="Need not found")
            matches = list(session.query(WsMatch).filter_by(need_id=need.id))
            sugg = [s for s in ws.suggest_capabilities(session, need, limit=8)
                    if ws.can_see(principal, gov, s.item)] if need.status == "validated" else []
            return templates.TemplateResponse(request, "ws_need.html", _ctx(
                principal, need=need, matches=matches, suggestions=sugg, note=note, error=error,
                visible={m.capability_id for m in matches if ws.can_see(principal, gov, m.capability)}))
        finally:
            session.close()

    @app.post("/workspace/need/{need_id}/validate")
    def need_validate(need_id: str, back: str = Form("")):
        principal = _auth("workspace")
        to = "/workspace" if back == "/workspace" else f"/workspace/need/{need_id}"
        session = session_factory()
        try:
            need = session.get(WsNeed, _uuid(need_id))
            if need is None:
                raise HTTPException(status_code=404, detail="Need not found")
            try:
                ws.validate_need(session, need, by=principal.name)
            except ws.WorkspaceError as exc:
                return _go(to, error=str(exc))
            return _go(to, note=f"Accepted — “{need.title}” is now a Need and can be matched.")
        finally:
            session.close()

    # -- triage: dismiss with a reason, or snooze (the record is never changed by a snooze)
    @app.post("/workspace/need/{need_id}/dismiss")
    def need_dismiss(need_id: str, reason: str = Form("")):
        principal = _auth("workspace")
        session = session_factory()
        try:
            need = session.get(WsNeed, _uuid(need_id))
            if need is None:
                raise HTTPException(status_code=404, detail="Need not found")
            try:
                ws.dismiss_need(session, need, by=principal.name, reason=reason)
            except ws.WorkspaceError as exc:
                session.rollback()
                return _go("/workspace", error=str(exc))
            return _go("/workspace", note=f"Dismissed “{need.title}” — the reason is kept.")
        finally:
            session.close()

    @app.post("/workspace/need/{need_id}/snooze")
    def need_snooze(need_id: str, until: str = Form("")):
        from datetime import date

        from ..worklist import load_worklist_config, snooze

        principal = _auth("workspace")
        session = session_factory()
        try:
            need = session.get(WsNeed, _uuid(need_id))
            if need is None or need.status != "draft":
                return _go("/workspace", error="only a submission waiting in triage can be snoozed")
            try:
                when = date.fromisoformat(until) if until else None
                row = snooze(session, triage_item(need), person=principal.name, until=when, today=date.today(),
                             cfg=load_worklist_config(f"{config_dir}/worklist.yaml"))
            except ValueError as exc:
                return _go("/workspace", error=str(exc) if "after today" in str(exc) else "invalid date")
            return _go("/workspace", note=f"Snoozed until {row.until.isoformat()} — it comes back earlier if edited.")
        finally:
            session.close()

    @app.post("/workspace/drafts")
    def need_drafts():
        _auth("workspace")
        session = session_factory()
        try:
            n = ws.draft_needs_from_roadmaps(session, by="engine")
        finally:
            session.close()
        return _go("/workspace", note=f"{n} new AI draft(s) from roadmaps and regulation — validate before use."
                   if n else "No new drafts: every roadmap document already has one.")

    # -- Capabilities ----------------------------------------------------------
    @app.get("/workspace/capability/new", response_class=HTMLResponse)
    def capability_form(request: Request, error: str | None = None):
        principal = _auth("open_capability")
        return templates.TemplateResponse(request, "ws_form.html", _ctx(principal, form="capability", error=error))

    @app.post("/workspace/capability")
    def capability_create(title: str = Form(""), description: str = Form(""), kind: str = Form("competence"),
                          group_name: str = Form(""), synthetic: str = Form("")):
        principal = _auth("open_capability")
        session = session_factory()
        try:
            try:
                cap = ws.create_capability(
                    session, title=title, description=description, kind=kind, opened_by=principal.name,
                    group_name=group_name, owner=principal.name, synthetic=synthetic == "on", gov=gov)
            except (ws.WorkspaceError, DataProtectionError) as exc:
                session.rollback()
                return _go("/workspace/capability/new", error=str(exc))
            return _go(f"/workspace/capability/{cap.id}", note="Capability opened.")
        finally:
            session.close()

    @app.post("/asset/{asset_id}/capability")
    def capability_from_asset(asset_id: str):
        from ..repository import get_asset

        principal = _auth("open_capability")
        session = session_factory()
        try:
            asset = get_asset(session, _uuid(asset_id))
            if asset is None:
                raise HTTPException(status_code=404, detail="asset not found")
            try:
                cap = ws.capability_from_asset(session, asset, opened_by=principal.name, gov=gov)
            except (ws.WorkspaceError, DataProtectionError) as exc:
                session.rollback()
                return _go(f"/asset/{asset_id}", error=str(exc))
            return _go(f"/workspace/capability/{cap.id}", note="Opened in the Matching Workspace.")
        finally:
            session.close()

    @app.get("/workspace/capability/{cap_id}", response_class=HTMLResponse)
    def capability_detail(request: Request, cap_id: str, note: str | None = None, error: str | None = None):
        principal = _auth("view")
        session = session_factory()
        try:
            cap = session.get(WsCapability, _uuid(cap_id))
            if cap is None or not ws.can_see(principal, gov, cap):
                # same answer whether it does not exist or is confidential to you
                raise HTTPException(status_code=404, detail="Capability not found")
            matches = list(session.query(WsMatch).filter_by(capability_id=cap.id))
            return templates.TemplateResponse(request, "ws_capability.html", _ctx(
                principal, cap=cap, matches=matches, suggestions=ws.suggest_needs(session, cap, limit=8),
                note=note, error=error))
        finally:
            session.close()

    # -- Matches ---------------------------------------------------------------
    @app.post("/workspace/match")
    def match_create(need_id: str = Form(...), capability_id: str = Form(...), back: str = Form("need"),
                     note: str = Form("")):
        principal = _auth("workspace")
        session = session_factory()
        try:
            need = session.get(WsNeed, _uuid(need_id))
            cap = session.get(WsCapability, _uuid(capability_id))
            if need is None or cap is None or not ws.can_see(principal, gov, cap):
                raise HTTPException(status_code=404, detail="not found")
            try:
                m = ws.propose_match(session, need, cap, proposed_by=principal.name, note=note or None)
            except ws.WorkspaceError as exc:
                session.rollback()
                path = f"/workspace/need/{need_id}" if back == "need" else f"/workspace/capability/{capability_id}"
                return _go(path, error=str(exc))
            return _go(f"/workspace/match/{m.id}", note="Match proposed — open the dialogue.")
        finally:
            session.close()

    @app.get("/workspace/match/{match_id}", response_class=HTMLResponse)
    def match_detail(request: Request, match_id: str, note: str | None = None, error: str | None = None):
        principal = _auth("view")
        session = session_factory()
        try:
            m = ws.get_match(session, _uuid(match_id))
            if m is None:
                raise HTTPException(status_code=404, detail="Match not found")
            return templates.TemplateResponse(request, "ws_match.html", _ctx(
                principal, m=m, cap_visible=ws.can_see(principal, gov, m.capability),
                moves=ws.TRANSITIONS.get(m.state, ()), NEEDS_TEXT=ws.NEEDS_TEXT,
                MATCH_STATES=ws.MATCH_STATES, note=note, error=error))
        finally:
            session.close()

    def _match_action(match_id: str, fn):
        principal = _auth("workspace")
        session = session_factory()
        try:
            m = ws.get_match(session, _uuid(match_id))
            if m is None:
                raise HTTPException(status_code=404, detail="Match not found")
            try:
                msg = fn(session, m, principal)
            except ws.WorkspaceError as exc:
                session.rollback()
                return _go(f"/workspace/match/{match_id}", error=str(exc))
            return _go(f"/workspace/match/{match_id}", note=msg)
        finally:
            session.close()

    @app.post("/workspace/match/{match_id}/move")
    def match_move(match_id: str, to: str = Form(...), text: str = Form("")):
        def fn(session, m, principal):
            ws.move_match(session, m, to, actor=principal.name, text=text)
            return f"Now: {ws.STATE_LABELS[to]}."
        return _match_action(match_id, fn)

    @app.post("/workspace/match/{match_id}/note")
    def match_note(match_id: str, text: str = Form("")):
        def fn(session, m, principal):
            ws.add_note(session, m, actor=principal.name, text=text)
            return "Note added to the record."
        return _match_action(match_id, fn)
