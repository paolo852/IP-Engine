"""Web layer for the personal and portfolio views (benchmark-derived redesign,
docs/ux-benchmark.md):

* **My work** — the person's queue ("needs your action", sorted by deadline
  risk) apart from what others must do ("for your information"); snooze returns
  an item on a date or as soon as the item itself changes (Linear's Inbox).
* **Portfolio** — one table of every asset with its next-action state kept apart
  from the "stuck" signal (Pipedrive's lesson: never one red meaning two things),
  saved views per role, and bulk actions that never move a stage (assign owner,
  add to a wave, export). Stage moves stay one by one, on the asset page.
* **Renewals** — every deadline in the window with the Engine's suggestion, its
  reasons and the decision form on the same row (Anaqua / Inteum pattern).

The start screen is a per-browser choice (a cookie), not a setting for everyone.
"""

from __future__ import annotations

import csv
import io
import uuid
from datetime import date, timedelta
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..governance import AuthorizationError, authorize

START_SCREENS = {"mywork": "My work", "portfolio": "Portfolio", "board": "Pipeline board"}
VIEW_AS = {"tto": "TTO", "t2m": "T2M Unit", "committee": "Committee", "all": "Everyone"}
ROLE_LABELS = {"tto": "TTO office", "analyst": "T2M Unit", "committee": "Deal-flow committee",
               "admin": "Administrator", "viewer": "Viewer", "researcher": "Researcher",
               "partner": "Partner company", "expert": "Pilot expert",
               "ip_counsel": "IP counsel"}
# Saved views (presets). Filters are in the URL, so any filtered view can be bookmarked too.
PORTFOLIO_VIEWS = {
    "all": "All assets",
    "mine": "Mine",
    "attention": "Needs attention",
    "committee": "Committee",
    "new_ip": "New IP",
    "parked": "Parked & watch",
}
_OPEN = ("screen", "map_adopters", "validate", "decide", "execute", "brief")


def item_badge(item, today: date) -> tuple[str, str]:
    """The one badge on a queue row: deadline first, then stuck, else 'no date'."""
    if item.due is not None:
        days = (item.due - today).days
        if days < 0:
            return "overdue", f"Overdue {-days} d"
        if days == 0:
            return "today", "Today"
        if item.kind == "renewal":  # inside the renewal window: never shown as relaxed
            return ("medium" if item.risk == "low" else item.risk), f"Renewal · {days} d"
        return item.risk, f"Due · {days} d"
    if item.stuck:
        return "stuck", f"Stuck {item.stuck} d"
    if item.kind == "triage":
        return "low", "To triage"
    return "low", "No date"


def load_glossary(path: str) -> dict:
    import yaml

    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}
    terms = data.get("terms") or {}
    return {str(k): str(v) for k, v in terms.items()}


def load_ui_config(path: str) -> dict:
    import yaml

    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except FileNotFoundError:
        data = {}
    return {"analysis_open_for": list(data.get("analysis_open_for") or [])}


def _term(glossary: dict, key: str, text: str | None = None):
    """The term with its plain meaning on hover (dotted underline); plain text if unknown."""
    from markupsafe import Markup, escape

    shown = escape(text if text is not None else key.replace("_", " "))
    meaning = glossary.get(key)
    if not meaning:
        return Markup(shown)
    return Markup(f'<abbr class="term" title="{escape(meaning)}">{shown}</abbr>')


def hypothesis_parts(text: str | None) -> dict:
    """A need hypothesis in two parts for the page: one line that keeps the word
    "Hypothesis" (rule 4: never shown as a need) and, behind a click, how to test it."""
    text = (text or "").strip()
    body = text
    for prefix in ("Hypothesis (unvalidated, not a confirmed need):", "Hypothesis:"):
        if body.startswith(prefix):
            body = body[len(prefix):].strip()
            break
    short, sep, rest = body.partition(" — ")
    return {"short": f"Hypothesis: {short}", "rest": (rest[:1].upper() + rest[1:]) if sep else
            "Not a confirmed need until a company confirms it in an interview."}


def register_home_routes(app: FastAPI, *, session_factory, principal_fn, gov, can, templates, cfgs: dict,
                         min_coverage: float) -> None:
    from ..renewal import DECISIONS, load_renewal_config, renewal_brief, renewals_due
    from ..worklist import QUEUE_FOR_ROLE, asset_signals, load_worklist_config, my_work, snooze, unsnooze, work_items

    config_dir = cfgs["config_dir"]

    def _wcfg():
        return load_worklist_config(f"{config_dir}/worklist.yaml")

    def _rcfg():
        return load_renewal_config(f"{config_dir}/renewal.yaml")

    def _auth(permission: str):
        principal = principal_fn()
        try:
            authorize(principal, permission, gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return principal

    def _default_view(principal) -> str:
        actors = QUEUE_FOR_ROLE.get(principal.role, ())
        return actors[0] if len(actors) == 1 else "all"

    def _actors(view: str) -> tuple[str, ...]:
        return QUEUE_FOR_ROLE["admin"] if view == "all" else (view,)

    # -- shared navigation counts (sidebar) -------------------------------------
    def nav_counts() -> dict:
        principal = principal_fn()
        session = session_factory()
        try:
            from sqlalchemy import func, select

            from ..db.models import Asset, WsNeed

            today = date.today()
            view = _default_view(principal)
            work = my_work(session, person=principal.name, actors=_actors(view), today=today, cfg=_wcfg(),
                           renewal_cfg=_rcfg())
            return {
                "mine": len(work.mine),
                "assets": session.execute(select(func.count()).select_from(Asset)).scalar_one(),
                "renewals": len(renewals_due(session, today=today, cfg=_rcfg())),
                "triage": session.execute(select(func.count()).select_from(WsNeed)
                                          .where(WsNeed.status == "draft")).scalar_one(),
            }
        except Exception:  # navigation counts must never break a page
            return {}
        finally:
            session.close()

    templates.env.globals["nav_counts"] = nav_counts
    templates.env.globals["role_label"] = lambda role: ROLE_LABELS.get(role, role)
    # One colour per Engine recommendation, the same on every page (T36).
    templates.env.globals["hyp_parts"] = hypothesis_parts
    glossary = load_glossary(f"{config_dir}/glossary.yaml")
    ui = load_ui_config(f"{config_dir}/ui.yaml")
    templates.env.globals["GLOSSARY"] = glossary
    templates.env.globals["UI"] = ui
    templates.env.globals["term"] = lambda key, text=None: _term(glossary, key, text)
    templates.env.globals["REC_PILL"] = {"advance": "sprint", "investigate": "watch", "park": "park", "release": "park"}

    def _base(principal, nav: str, **kw) -> dict:
        return dict(principal=principal, mode=gov.mode, nav=nav, **kw)

    # -- start screen ------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def start(request: Request, note: str | None = None):
        choice = request.cookies.get("forge_start", "mywork")
        if choice == "portfolio":
            return RedirectResponse(url="/portfolio", status_code=303)
        if choice == "board":
            return RedirectResponse(url="/board", status_code=303)
        return my_work_page(request, note=note)

    @app.post("/start-screen")
    def set_start(choice: str = Form(...)):
        if choice not in START_SCREENS:
            raise HTTPException(status_code=400, detail="unknown start screen")
        target = {"mywork": "/my-work", "portfolio": "/portfolio", "board": "/board"}[choice]
        resp = RedirectResponse(url=f"{target}?note={quote('Start screen: ' + START_SCREENS[choice])}",
                                status_code=303)
        resp.set_cookie("forge_start", choice, max_age=365 * 24 * 3600, samesite="lax")
        return resp

    # -- My work -------------------------------------------------------------------
    @app.get("/my-work", response_class=HTMLResponse)
    def my_work_page(request: Request, note: str | None = None, error: str | None = None):
        from sqlalchemy import func, select

        from ..db.models import Asset
        from ..workflow import FLOW, STAGE_LABELS, agreement_rate, pipeline

        principal = _auth("view")
        view = request.query_params.get("as") or _default_view(principal)
        if view not in VIEW_AS:
            view = _default_view(principal)
        today = date.today()
        cfg, rcfg = _wcfg(), _rcfg()
        session = session_factory()
        try:
            work = my_work(session, person=principal.name, actors=_actors(view), today=today, cfg=cfg,
                           renewal_cfg=rcfg)
            every = work.mine + work.others + [i for i, _ in work.snoozed]
            suggestions = {}
            for item in every:
                if item.kind == "renewal":
                    asset = session.get(Asset, uuid.UUID(item.key.split(":")[1]))
                    brief = renewal_brief(session, asset, today=today, cfg=rcfg, trl_cfg=cfgs["trl"],
                                          diagnosis_cfgs=cfgs["diagnosis"])
                    suggestions[item.key] = DECISIONS.get(brief.suggestion) if brief.suggestion else None
            lanes = pipeline(session, today=today)
            counts = [(s, STAGE_LABELS[s], len(lanes[s])) for s in ("brief",) + FLOW[:5]]
            off = sum(len(lanes[s]) for s in ("parked", "watch"))
            agree, decided = agreement_rate(session)
            n_assets = session.execute(select(func.count()).select_from(Asset)).scalar_one()
            renewals = len(renewals_due(session, today=today, cfg=rcfg))
            stuck = sum(1 for s in asset_signals(session, today=today, cfg=cfg).values() if s["stuck"])
        finally:
            session.close()
        upcoming = sorted((i for i in every if i.due and i.due >= today), key=lambda i: i.due)[:6]
        return templates.TemplateResponse(request, "mywork.html", _base(
            principal, "mywork", work=work, view=view, VIEW_AS=VIEW_AS, today=today, badge=item_badge,
            suggestions=suggestions, upcoming=upcoming, counts=counts, off=off, agree=agree, decided=decided,
            n_assets=n_assets, renewals=renewals, stuck=stuck, window=rcfg.window_days,
            default_snooze=(today + timedelta(days=cfg.default_snooze_days)).isoformat(),
            min_snooze=(today + timedelta(days=1)).isoformat(),
            START_SCREENS=START_SCREENS, start=request.cookies.get("forge_start", "mywork"),
            note=note, error=error))

    def _back_to_work(view: str | None, *, note=None, error=None):
        q = {}
        if view in VIEW_AS:
            q["as"] = view
        if error:
            q["error"] = error
        elif note:
            q["note"] = note
        return RedirectResponse(url="/my-work" + ("?" + urlencode(q) if q else ""), status_code=303)

    @app.post("/my-work/snooze")
    def snooze_item(key: str = Form(...), until: str = Form(""), view: str = Form("")):
        principal = _auth("view")
        today = date.today()
        try:
            when = date.fromisoformat(until) if until else None
        except ValueError:
            return _back_to_work(view, error="invalid date")
        session = session_factory()
        try:
            item = next((i for i in work_items(session, today=today, cfg=_wcfg(), renewal_cfg=_rcfg())
                         if i.key == key), None)
            if item is None:
                return _back_to_work(view, error="that item is no longer open")
            try:
                row = snooze(session, item, person=principal.name, until=when, today=today, cfg=_wcfg())
            except ValueError as exc:
                return _back_to_work(view, error=str(exc))
            return _back_to_work(view, note=f"Snoozed until {row.until.isoformat()} — it comes back "
                                             "earlier if the item changes.")
        finally:
            session.close()

    @app.post("/my-work/unsnooze")
    def unsnooze_item(key: str = Form(...), view: str = Form("")):
        principal = _auth("view")
        session = session_factory()
        try:
            unsnooze(session, key=key, person=principal.name)
        finally:
            session.close()
        return _back_to_work(view, note="Back in your queue.")

    # -- Portfolio -----------------------------------------------------------------
    def _portfolio_rows(session, principal, today):
        from sqlalchemy import select

        from ..db.models import Asset, AssetStage
        from ..output.decisions import dashboard
        from ..workflow import STAGE_LABELS

        cfg = _wcfg()
        signals = asset_signals(session, today=today, cfg=cfg)
        stage_rows = {r.asset_id: r for r in session.execute(select(AssetStage)).scalars()}
        scores = {r.asset_id: r for r in dashboard(session)}
        from ..causes import load_causes_config
        from ..priority import load_priority_config, portfolio_priorities

        # The Engine's recommendation is the one signal shown per asset (T36); the
        # ventureability score stays on the asset page's grounding appendix.
        sl = portfolio_priorities(session, diagnosis_cfgs=cfgs["diagnosis"],
                                  causes_cfg=load_causes_config(f"{config_dir}/causes.yaml"),
                                  cfg=load_priority_config(f"{config_dir}/priority.yaml"), capacity=0, today=today)
        priorities = {p.asset_id: p for p in sl.rows}
        my_actors = QUEUE_FOR_ROLE.get(principal.role, ())
        from ..worklist import actor_of

        rows = []
        for asset in session.execute(select(Asset).order_by(Asset.created_at)).scalars():
            sig = signals.get(asset.id) or {}
            sr = stage_rows.get(asset.id)
            act = sig.get("action")
            rows.append(dict(
                asset=asset, stage=sig.get("stage", "screen"), stage_label=STAGE_LABELS[sig.get("stage", "screen")],
                act=act, state=sig.get("state"), risk=sig.get("risk"), stuck=sig.get("stuck"), last=sig.get("last"),
                owner=sr.owner if sr else None, wave=sr.wave if sr else None,
                track=sr.track if sr else "stock", score=scores.get(asset.id), priority=priorities.get(asset.id),
                mine=bool((sr and sr.owner == principal.name) or (act and actor_of(act.who) in my_actors)),
            ))
        return rows

    def _apply_view(rows, view, stage, q):
        if view == "mine":
            rows = [r for r in rows if r["mine"]]
        elif view == "attention":
            rows = [r for r in rows if r["stage"] in _OPEN and (
                r["stuck"] or r["state"] == "overdue" or (r["act"] and r["act"].blocked_by))]
        elif view == "committee":
            rows = [r for r in rows if r["stage"] in ("decide", "execute", "done")]
        elif view == "new_ip":
            rows = [r for r in rows if r["track"] == "new_ip"]
        elif view == "parked":
            rows = [r for r in rows if r["stage"] in ("parked", "watch", "released")]
        if stage:
            rows = [r for r in rows if r["stage"] == stage]
        if q:
            ql = q.lower()
            rows = [r for r in rows if ql in (r["asset"].title or "").lower()
                    or ql in (r["owner"] or "").lower() or ql in (r["wave"] or "").lower()]
        return rows

    @app.get("/glossary", response_class=HTMLResponse)
    def glossary_page(request: Request):
        principal = principal_fn()
        return templates.TemplateResponse(request, "glossary.html", _base(principal, "glossary"))

    @app.get("/portfolio", response_class=HTMLResponse)
    def portfolio(request: Request, view: str = "all", stage: str = "", q: str = "",
                  note: str | None = None, error: str | None = None):
        from ..workflow import STAGE_LABELS

        principal = _auth("view")
        if view not in PORTFOLIO_VIEWS:
            view = "all"
        today = date.today()
        session = session_factory()
        try:
            all_rows = _portfolio_rows(session, principal, today)
        finally:
            session.close()
        rows = _apply_view(all_rows, view, stage, q)
        view_counts = {v: len(_apply_view(all_rows, v, "", "")) for v in PORTFOLIO_VIEWS}
        waves = sorted({r["wave"] for r in all_rows if r["wave"]})
        return templates.TemplateResponse(request, "portfolio.html", _base(
            principal, "portfolio", rows=rows, total=len(all_rows), view=view, stage=stage, q=q,
            VIEWS=PORTFOLIO_VIEWS, view_counts=view_counts, STAGE_LABELS=STAGE_LABELS, waves=waves,
            min_coverage=min_coverage, today=today, note=note, error=error,
            can_bulk=can(principal, "validate"), can_ingest=can(principal, "ingest")))

    @app.get("/assets")
    def assets_redirect():
        return RedirectResponse(url="/portfolio", status_code=307)

    @app.post("/portfolio/bulk")
    async def portfolio_bulk(request: Request):
        """Bulk actions that never move a stage: assign owner, add to a wave, export."""
        from ..db.models import Asset
        from ..workflow import get_stage_row, set_owner, set_wave

        form = await request.form()
        action = form.get("action", "")
        back = form.get("back") or "/portfolio"
        if not back.startswith("/portfolio"):
            back = "/portfolio"
        ids = []
        for raw in form.getlist("ids"):
            try:
                ids.append(uuid.UUID(raw))
            except ValueError:
                continue
        sep = "&" if "?" in back else "?"
        if not ids:
            return RedirectResponse(url=f"{back}{sep}error={quote('select at least one asset')}", status_code=303)
        principal = _auth("view" if action == "export" else "validate")
        today = date.today()
        session = session_factory()
        try:
            assets = [a for a in (session.get(Asset, i) for i in ids) if a is not None]
            if action == "export":
                rows = {r["asset"].id: r for r in _portfolio_rows(session, principal, today)}
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["asset_id", "title", "type", "step", "next_action_by", "next_action", "due",
                            "state", "stuck_days", "owner", "wave", "score"])
                for a in assets:
                    r = rows[a.id]
                    act = r["act"]
                    sc = r["score"]
                    w.writerow([a.id, a.title, a.asset_type.value, r["stage_label"], act.who if act else "",
                                act.what if act else "", act.due.isoformat() if act and act.due else "",
                                r["state"] or "", r["stuck"] or "", r["owner"] or "", r["wave"] or "",
                                f"{sc.engine_score:.2f}" if sc and sc.engine_score is not None else ""])
                return Response(content=buf.getvalue(), media_type="text/csv",
                                headers={"Content-Disposition": 'attachment; filename="forge-portfolio.csv"'})
            if action == "assign":
                owner = (form.get("owner") or "").strip()
                for a in assets:
                    row = get_stage_row(session, a.id)
                    set_owner(session, a, owner=owner or None, next_step=row.next_step if row else None)
                msg = (f"Owner {owner} assigned to {len(assets)} asset(s)." if owner
                       else f"Owner cleared on {len(assets)} asset(s).")
            elif action == "wave":
                wave = (form.get("wave") or "").strip()
                for a in assets:
                    set_wave(session, a.id, wave or None)
                msg = (f"{len(assets)} asset(s) added to wave “{wave}”." if wave
                       else f"Wave cleared on {len(assets)} asset(s).")
            else:
                raise HTTPException(status_code=400, detail="unknown bulk action")
        finally:
            session.close()
        return RedirectResponse(url=f"{back}{sep}note={quote(msg)}", status_code=303)

    # -- Renewals ------------------------------------------------------------------
    @app.get("/renewals", response_class=HTMLResponse)
    def renewals_page(request: Request, note: str | None = None, error: str | None = None):
        from sqlalchemy import select

        from ..db.models import Asset, RenewalDecision
        from ..renewal import next_due

        principal = _auth("view")
        today = date.today()
        rcfg = _rcfg()
        session = session_factory()
        try:
            due = []
            for asset, d in renewals_due(session, today=today, cfg=rcfg):
                brief = renewal_brief(session, asset, today=today, cfg=rcfg, trl_cfg=cfgs["trl"],
                                      diagnosis_cfgs=cfgs["diagnosis"])
                due.append(dict(asset=asset, due=d, days=(d - today).days, brief=brief))
            due_ids = {r["asset"].id for r in due}
            later = []
            for asset in session.execute(select(Asset).order_by(Asset.title)).scalars():
                if asset.id in due_ids:
                    continue
                d = next_due(asset, today=today, cfg=rcfg)
                if d is not None and (d - today).days > rcfg.window_days:
                    later.append(dict(asset=asset, due=d, days=(d - today).days))
            later.sort(key=lambda r: r["due"])
            decided = [(session.get(Asset, r.asset_id), r) for r in session.execute(
                select(RenewalDecision).order_by(RenewalDecision.decided_at.desc()).limit(10)).scalars()]
        finally:
            session.close()
        return templates.TemplateResponse(request, "renewals.html", _base(
            principal, "renewals", due=due, later=later[:8], decided=decided, DECISIONS=DECISIONS,
            window=rcfg.window_days, today=today, can_renew=can(principal, "renew"), note=note, error=error))
