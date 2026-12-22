"""Web pages of the IP check (T39): list, case page, forms and the .md file.

``ip_case`` builds the file; ``ip_review`` (IP counsel) reviews comparisons and settles
points; ``decide`` (committee) approves the price assumptions and records the decision."""

from __future__ import annotations

import os
import re
import uuid
from datetime import date
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import epo_search as epo
from .. import ipcase as ip
from ..db.models import Asset, IpCase
from ..governance import AuthorizationError, authorize, permissions_for


def _date(value: str, what: str, *, required: bool = False) -> date | None:
    value = (value or "").strip()
    if not value:
        if required:
            raise ip.IpCaseError(f"{what} is required")
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ip.IpCaseError(f"{what}: use YYYY-MM-DD") from exc


def _int(value: str, what: str) -> int | None:
    value = (value or "").strip()
    if not value:
        return None
    if not value.isdigit():
        raise ip.IpCaseError(f"{what} must be a whole number")
    return int(value)


def epo_client(config_dir: str):
    """The EPO client, or IpCaseError saying why there is none."""
    if not (os.environ.get("FORGE_EPO_OPS_KEY") and os.environ.get("FORGE_EPO_OPS_SECRET")):
        raise ip.IpCaseError("EPO access is not configured (FORGE_EPO_OPS_KEY, FORGE_EPO_OPS_SECRET): enter it by hand")
    from ..config import load_connectors_config
    from ..connectors.epo_ops import OpsClient, OpsSettings

    return OpsClient(OpsSettings.from_config(load_connectors_config(f"{config_dir}/connectors.yaml")))


def register_ip_routes(app: FastAPI, *, session_factory, principal_fn, gov, templates, config_dir: str) -> None:
    from ..output.ip_report import to_markdown

    cfg_path = f"{config_dir}/ipcase.yaml"

    def _perms(principal) -> frozenset:
        try:
            return permissions_for(principal.role, gov)
        except AuthorizationError:
            return frozenset()

    def _need(principal, perm: str) -> None:
        try:
            authorize(principal, perm, gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    def _get(session, cid: str, principal) -> IpCase:
        try:
            case = session.get(IpCase, uuid.UUID(cid))
        except ValueError:
            case = None
        # a case the reader may not see looks like one that does not exist
        if case is None or not ip.can_see(principal, gov, case):
            raise HTTPException(status_code=404, detail="IP check not found")
        return case

    def _child(items, iid: str, what: str):
        row = next((x for x in items if str(x.id) == iid), None)
        if row is None:
            raise HTTPException(status_code=404, detail=f"{what} not found")
        return row

    @app.get("/ip-checks", response_class=HTMLResponse)
    def ip_list(request: Request, asset: str = "", error: str | None = None) -> HTMLResponse:
        principal = principal_fn()
        perms = _perms(principal)
        if not perms & {"ip_case", "ip_review", "decide"}:
            raise HTTPException(status_code=403, detail="role may not see IP checks")
        cfg = ip.load_ipcase_config(cfg_path)
        session = session_factory()
        try:
            rows = [(c, ip.summarise(c, cfg), ip.last_decision(c)) for c in ip.cases_for(session)
                    if ip.can_see(principal, gov, c)]
            assets = session.query(Asset).order_by(Asset.title).all() if "ip_case" in perms else []
            return templates.TemplateResponse(request, "ip_list.html", {
                "rows": rows, "assets": assets, "picked": asset, "ip": ip, "can_edit": "ip_case" in perms,
                "principal": principal, "mode": gov.mode, "nav": "ipchecks", "error": error})
        finally:
            session.close()

    @app.post("/ip-checks")
    async def ip_create(request: Request):
        principal = principal_fn()
        _need(principal, "ip_case")
        f = await request.form()
        session = session_factory()
        try:
            try:
                asset = session.get(Asset, uuid.UUID(str(f.get("asset_id") or "")))
            except ValueError:
                asset = None
            try:
                if asset is None:
                    raise ip.IpCaseError("choose the asset")
                case = ip.create_case(session, asset, title=str(f.get("title") or ""), question=str(f.get("question") or ""),
                                      by=principal.name, confidential=bool(f.get("confidential")),
                                      relevant_date=_date(str(f.get("relevant_date") or ""), "relevant date"))
            except ip.IpCaseError as exc:
                session.rollback()
                return RedirectResponse("/ip-checks?error=" + quote(str(exc)), status_code=303)
            session.commit()
            return RedirectResponse(f"/ip-check/{case.id}", status_code=303)
        finally:
            session.close()

    @app.get("/ip-check/{cid}", response_class=HTMLResponse)
    def ip_page(request: Request, cid: str, note: str | None = None, error: str | None = None) -> HTMLResponse:
        principal = principal_fn()
        cfg = ip.load_ipcase_config(cfg_path)
        session = session_factory()
        try:
            case = _get(session, cid, principal)
            perms = _perms(principal)
            prior, closest = ip.prior_art(case)
            return templates.TemplateResponse(request, "ip_case.html", {
                "case": case, "s": ip.summarise(case, cfg), "ip": ip, "v": ip.current_version(case),
                "charts": [ip.chart(case, r) for r in case.references], "suspended": ip.suspended,
                "prior": prior, "closest": closest, "fto": ip.fto_table(case, cfg), "easy": ip.easy_variants(case, cfg), "espacenet": epo.espacenet,
                "decision": ip.last_decision(case), "can_edit": "ip_case" in perms, "can_review": "ip_review" in perms,
                "can_decide": "decide" in perms, "today": date.today(), "principal": principal, "mode": gov.mode,
                "nav": "ipchecks", "note": note, "error": error})
        finally:
            session.close()

    @app.get("/ip-check/{cid}/file.md")
    def ip_md(cid: str) -> Response:
        principal = principal_fn()
        session = session_factory()
        try:
            case = _get(session, cid, principal)
            return Response(to_markdown(case, ip.load_ipcase_config(cfg_path)), media_type="text/markdown; charset=utf-8",
                            headers={"Content-Disposition": 'attachment; filename="forge-ip-check.md"'})
        finally:
            session.close()

    # -- changes: one route per form, all with the same frame ---------------------------
    def _version(session, case, f, by):
        r = ip.add_version(session, case, label=f("label"), description=f("description"), source=f("source"), by=by)
        extra = f": {r['again']} comparison row(s) to redo, {r['reopened']} conclusion(s) reopened" if r["version"].seq > 1 else ""
        return f"version {r['version'].label} recorded{extra}"

    def _confirm(session, case, f, by):
        ip.confirm_version(session, case, _child(case.versions, f("id"), "version"), by=by)
        return "version confirmed"

    def _activity(session, case, f, by):
        rows = [dict(r) for r in case.activities or []]
        if f("remove"):
            rows = [r for r in rows if f"{r['country']}:{r['activity']}" != f("remove")]
        else:
            rows += [{"country": c, "activity": f("activity"), "by": f("by"), "third_party": bool(f("third_party")),
                      "start": f("start"), "market": f("market")} for c in ip.countries_of(f("country"))]
            if len(rows) == len(case.activities or []):
                raise ip.IpCaseError("country is required")
        r = ip.set_activities(session, case, rows, by=by)
        return f"activities updated; {r['reopened']} conclusion(s) reopened"

    def _right(session, case, f, by):
        terms = {k: f(k).strip() for k in ("exclusive", "field", "territories", "sublicence", "improvements", "termination",
                                           "commercial_use", "third_party", "protection", "transfer_plan", "public_funding",
                                           "grant_agreement", "consortium_agreement", "access_rights")}
        if terms["territories"].lower() == "worldwide":
            terms["territories"] = "worldwide"
        ip.save_right(session, case, by=by, right=_child(case.rights, f("id"), "right") if f("id") else None,
                      kind=f("kind"), name=f("name"), holder=f("holder"), grantor=f("grantor"),
                      grant_document=f("grant_document"), contributors=f("contributors"), terms=terms, source=f("source"))
        return "right saved"

    def _reference(session, case, f, by):
        data = dict(title=f("title"), number=f("number"), kind=f("kind"), source=f("source"), text=f("text"),
                    published_on=_date(f("published_on"), "publication date"),
                    effective_on=_date(f("effective_on"), "filing or priority date"))
        if f("fetch"):
            if not f("number").strip():
                raise ip.IpCaseError("enter the publication number to fetch")
            ref = epo.add_from_epo(session, case, f("number"), epo_client(config_dir), by=by, purpose=f("purpose"))
        else:
            ref = ip.add_reference(session, case, by=by, purpose=f("purpose"), family=f("family"), **data)
        return "document added" + ("" if ref.text else ": paste its claims to compare it")

    def _status(session, case, f, by):
        ip.set_status(session, case, _child(case.references, f("id"), "document"), by=by, country=f("country"),
                      status=f("status"), source=f("source"), checked=_date(f("checked"), "date of the check", required=True),
                      expires=_date(f("expires"), "expiry date"))
        return "status recorded"

    def _element(session, case, f, by):
        nums = {k: ip._num(f(k), k) for k in ("min", "max", "value")}
        numeric = {**nums, "unit": f("unit")} if any(v is not None for v in nums.values()) else None
        ip.add_element(session, case, _child(case.references, f("id"), "document"), by=by, text=f("text"), result=f("result"),
                       ref_quote=f("ref_quote"), product_quote=f("product_quote"), claim_no=_int(f("claim_no"), "claim") or 1,
                       depends_on=_int(f("depends_on"), "parent claim"), alt_group=f("alt_group"), numeric=numeric,
                       note=f("note"))
        return "row added"

    def _review(session, case, f, by):
        ip.review_element(session, case, _child(case.elements, f("id"), "row"), by=by, result=f("result"), note=f("note"),
                          ref_quote=f("ref_quote"), product_quote=f("product_quote"))
        return "row reviewed"

    def _propose(session, case, f, by):
        from ..enrichment.claim_compare import propose_chart
        from .adding import document_llm

        llm, why = document_llm(config_dir, gov)
        if llm is None:
            raise ip.IpCaseError(f"the Engine cannot propose the comparison: {why}. Add the rows by hand")
        r = propose_chart(session, case, _child(case.references, f("id"), "document"), llm,
                          cfg=ip.load_ipcase_config(cfg_path), by=by)
        return (f"{r.added} row(s) proposed, {len(r.suspended)} suspended because a quote or number did not hold, "
                f"{r.countered} with counter-evidence. A specialist reviews them")

    def _search(session, case, f, by):
        ip.add_search(session, case, by=by, purpose=f("purpose"), source=f("source"), query=f("query"),
                      run_on=_date(f("run_on"), "search date", required=True), countries=ip.countries_of(f("countries")),
                      results=_int(f("results"), "results"), exclusions=f("exclusions"), unavailable=f("unavailable"))
        return "search recorded"

    def _finding(session, case, f, by):
        depends = {"version": bool(f("on_version")), "countries": ip.countries_of(f("on_countries")),
                   "rights": [str(r.id) for r in case.rights if str(r.id) == f("on_right")],
                   "references": [str(r.id) for r in case.references if str(r.id) == f("on_reference")]}
        ip.add_finding(session, case, by=by, area=f("area"), nature=f("nature"), statement=f("statement"),
                       source=f("source"), would_change=f("would_change"), critical=bool(f("critical")), depends=depends)
        return "point added"

    def _settle(session, case, f, by):
        ip.settle_finding(session, case, _child(case.findings, f("id"), "point"), by=by, note=f("note"))
        return "point settled"

    def _reopen(session, case, f, by):
        ip.reopen_finding(session, case, _child(case.findings, f("id"), "point"), by=by, why=f("note"))
        return "point reopened"

    def _date_set(session, case, f, by):
        new = _date(f("relevant_date"), "relevant date")
        if new != case.relevant_date:
            ip.log(session, case, by, f"relevant date: {new or 'removed'} (was {case.relevant_date or 'not set'})")
            case.relevant_date = new
        return "relevant date saved: prior art classified again"

    def _disclosure(session, case, f, by):
        ip.add_disclosure(session, case, by=by, what=f("what"), on=_date(f("on"), "date", required=True))
        return "planned disclosure recorded"

    def _variant(session, case, f, by):
        ip.add_variant(session, case, by=by, description=f("description"), keeps_benefit=f("keeps_benefit"), source=f("source"),
                       months=ip._num(f("months"), "months"), cost=ip._num(f("cost"), "cost"),
                       loss_pct=ip._num(f("loss_pct"), "performance loss"))
        return "variant added"

    def _scenario(session, case, f, by):
        keys = ("first_year", "last_year", "cash_with", "cash_without", "sales", "probability_pct", "rate_pct", "integration",
                "upfront", "licensor_royalty_pct")
        years = int(ip.load_ipcase_config(cfg_path)["valuation"].get("max_years", 25))
        ip.add_scenario(session, case, by=by, label=f("label"), assumptions=f("assumptions"),
                        inputs=ip.scenario_inputs({k: f(k) for k in keys}, max_years=years))
        return "scenario computed"

    def _approve(session, case, f, by):
        ip.approve_scenario(session, case, _child(case.scenarios, f("id"), "scenario"), by=by)
        return "assumptions approved"

    def _decide(session, case, f, by):
        ip.decide(session, case, ip.load_ipcase_config(cfg_path), by=by, decision=f("decision"), rationale=f("rationale"),
                  conditions=f("conditions"))
        return "decision recorded"

    def _add_found(session, case, f, by):
        ref = epo.add_candidate(session, case, _child(case.candidates, f("id"), "document"), epo_client(config_dir), by=by)
        return f"{ref.number} added to the comparisons" + ("" if ref.text else ": EPO has no claims text, paste it")

    def _restore(session, case, f, by):
        epo.restore_candidate(session, case, _child(case.candidates, f("id"), "document"), by=by)
        return "document proposed again"

    def _reviewed(session, case, f, by):
        epo.review_search(session, case, _child(case.searches, f("id"), "search"), by=by)
        return "search reviewed"

    actions = {  # form -> (permission, handler, section of the page)
        "version": ("ip_case", _version, "product"), "confirm": ("ip_case", _confirm, "product"),
        "activity": ("ip_case", _activity, "product"), "right": ("ip_case", _right, "rights"),
        "reference": ("ip_case", _reference, "documents"), "status": ("ip_case", _status, "fto"),
        "element": ("ip_case", _element, "documents"), "propose": ("ip_case", _propose, "documents"),
        "review": ("ip_review", _review, "documents"), "search": ("ip_case", _search, "searches"),
        "finding": ("ip_case", _finding, "points"), "settle": ("ip_review", _settle, "points"),
        "reopen": ("ip_case", _reopen, "points"), "relevant-date": ("ip_case", _date_set, "patentability"),
        "disclosure": ("ip_case", _disclosure, "patentability"), "variant": ("ip_case", _variant, "price"),
        "scenario": ("ip_case", _scenario, "price"), "approve": ("decide", _approve, "price"),
        "decide": ("decide", _decide, "decision"), "add-found": ("ip_case", _add_found, "found"),
        "restore": ("ip_case", _restore, "found"), "review-search": ("ip_review", _reviewed, "searches"),
    }

    # -- EPO search (T40): form -> preview of what will be sent -> run -------------------
    @app.get("/ip-check/{cid}/epo-search", response_class=HTMLResponse)
    def search_form(request: Request, cid: str, purpose: str = "fto") -> HTMLResponse:
        principal = principal_fn()
        _need(principal, "ip_case")
        session = session_factory()
        try:
            return _search_page(request, _get(session, cid, principal), principal, purpose=purpose)
        finally:
            session.close()

    def _search_page(request, case, principal, *, purpose, concepts="", classes=None, plan=None, error=None, note=None):
        last = next((x for x in reversed(case.searches) if x.auto and x.purpose == purpose), None)
        if not concepts and last is not None:
            concepts = "\n".join("; ".join(g) for g in last.detail.get("concepts", []))
        return templates.TemplateResponse(request, "ip_search.html", {
            "case": case, "ip": ip, "purpose": purpose if purpose in ("fto", "prior_art") else "fto", "concepts": concepts,
            "classes": epo.asset_classes(case) if classes is None else classes, "plan": plan, "v": ip.current_version(case),
            "limits": epo.settings(ip.load_ipcase_config(cfg_path)), "principal": principal, "mode": gov.mode,
            "nav": "ipchecks", "error": error, "note": note}, status_code=200)

    @app.post("/ip-check/{cid}/epo-search")
    async def search_post(request: Request, cid: str):
        principal = principal_fn()
        _need(principal, "ip_case")
        form = await request.form()
        f = lambda k: str(form.get(k) or "")  # noqa: E731

        def work():
            session = session_factory()
            try:
                case, cfg = _get(session, cid, principal), ip.load_ipcase_config(cfg_path)
                shown = dict(purpose=f("purpose"), concepts=f("concepts"), classes=f("classes"))
                plan = None
                try:
                    if f("do") == "suggest":
                        from .adding import document_llm

                        llm, why = document_llm(config_dir, gov)
                        if llm is None:
                            raise ip.IpCaseError(f"the Engine cannot suggest concepts: {why}. Write them by hand")
                        shown["concepts"], shown["classes"] = epo.suggest(case, llm, cfg)
                        return _search_page(request, case, principal, **shown, note="Draft: check every term before the preview")
                    plan = epo.build_plan(case, cfg, purpose=f("purpose"), concepts=f("concepts"), classes=f("classes"))
                    if f("do") != "run":
                        return _search_page(request, case, principal, **shown, plan=plan)
                    if not f("checked"):
                        raise ip.IpCaseError("confirm that the terms reveal nothing confidential")
                    r = epo.run_search(session, case, plan, epo_client(config_dir), cfg=cfg, by=principal.name)
                    n = sum(c.search_id == r.id and c.status == "proposed" for c in case.candidates)
                    session.commit()
                    return RedirectResponse(f"/ip-check/{cid}?note=" + quote(f"search done: {n} document(s) to look at") + "#found",
                                            status_code=303)
                except ip.IpCaseError as exc:
                    session.rollback()
                    return _search_page(request, _get(session, cid, principal), principal, **shown, plan=plan, error=str(exc))
            finally:
                session.close()

        return await run_in_threadpool(work)

    @app.post("/ip-check/{cid}/exclude-found")
    async def exclude_found(request: Request, cid: str):
        principal = principal_fn()
        _need(principal, "ip_case")
        form = await request.form()
        session = session_factory()
        try:
            case = _get(session, cid, principal)
            try:
                n = epo.exclude_candidates(session, case, [str(x) for x in form.getlist("ids")], by=principal.name,
                                           reason=str(form.get("reason") or ""))
                session.commit()
                q = "note=" + quote(f"{n} document(s) excluded")
            except ip.IpCaseError as exc:
                session.rollback()
                q = "error=" + quote(str(exc))
            return RedirectResponse(f"/ip-check/{cid}?{q}#found", status_code=303)
        finally:
            session.close()

    @app.post("/ip-check/{cid}/{action}")
    async def ip_change(request: Request, cid: str, action: str):
        principal = principal_fn()
        if action not in actions:
            raise HTTPException(status_code=404, detail="unknown action")
        perm, handler, anchor = actions[action]
        _need(principal, perm)
        form = await request.form()

        def work():
            session = session_factory()
            try:
                case = _get(session, cid, principal)
                try:
                    msg = handler(session, case, lambda k: str(form.get(k) or ""), principal.name)
                    session.commit()
                    q = "note=" + quote(re.sub(r"\s+", " ", msg))
                except ip.IpCaseError as exc:
                    session.rollback()
                    q = "error=" + quote(str(exc))
                return RedirectResponse(f"/ip-check/{cid}?{q}#{anchor}", status_code=303)
            finally:
                session.close()

        return await run_in_threadpool(work)     # some of these call the EPO or the model
