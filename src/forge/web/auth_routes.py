"""Sign-in for the web UI (T33): middleware, login / logout, own password, user admin.

In ``auth.mode: demo`` nothing here is installed and the UI acts as FORGE_USER /
FORGE_ROLE (the public synthetic demo). In ``accounts`` mode every page needs a
signed-in user; the acting principal is the account's username and role.
"""

from __future__ import annotations

from contextvars import ContextVar
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from ..auth import (
    COOKIE,
    AuthError,
    SignedIn,
    change_password,
    create_user,
    get_user,
    recent_events,
    reset_password,
    resolve,
    set_active,
    set_role,
    sign_in,
    sign_out,
)

SIGNED_IN: ContextVar[SignedIn | None] = ContextVar("forge_signed_in", default=None)
PUBLIC = ("/login", "/healthz", "/favicon.ico")
CHANGE_ALLOWED = ("/account/password", "/logout")


def _safe_next(target: str | None) -> str:
    """Only same-site paths: never redirect a signed-in user to another host."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    return target


def register_auth(app: FastAPI, *, session_factory, gov, templates) -> None:
    templates.env.globals["signed_in"] = lambda: SIGNED_IN.get()
    if gov.auth_mode != "accounts":
        return

    def _lookup(token):
        session = session_factory()
        try:
            return resolve(session, token)
        finally:
            session.close()

    @app.middleware("http")
    async def require_sign_in(request: Request, call_next):
        path = request.url.path
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.headers.get("host"):
                return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
        if path in PUBLIC or path.startswith("/static/"):
            return await call_next(request)
        who = await run_in_threadpool(_lookup, request.cookies.get(COOKIE))
        if who is None:
            if request.method == "GET" and "json" not in path:
                return RedirectResponse(f"/login?next={quote(path)}", status_code=303)
            return JSONResponse({"detail": "sign in first"}, status_code=401)
        if who.must_change_password and path not in CHANGE_ALLOWED:
            if request.method == "GET":
                return RedirectResponse("/account/password", status_code=303)
            return JSONResponse({"detail": "choose your own password first"}, status_code=403)
        who.is_admin = "admin" in gov.roles.get(who.principal.role, ())
        token = SIGNED_IN.set(who)
        try:
            return await call_next(request)
        finally:
            SIGNED_IN.reset(token)

    def _cookie(resp, value: str | None) -> None:
        if value is None:
            resp.delete_cookie(COOKIE, path="/")
        else:
            resp.set_cookie(COOKIE, value, httponly=True, samesite="lax", secure=gov.secure_cookie,
                            max_age=int(gov.session_hours * 3600), path="/")

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str | None = None, error: str | None = None) -> HTMLResponse:
        return templates.TemplateResponse(request, "login.html", {"next": _safe_next(next), "error": error,
                                                                 "mode": gov.mode})

    @app.post("/login")
    def login(request: Request, username: str = Form(""), password: str = Form(""), next: str = Form("/")):
        session = session_factory()
        try:
            try:
                user, token = sign_in(session, gov, username, password)
            except AuthError as exc:
                return templates.TemplateResponse(
                    request, "login.html", {"next": _safe_next(next), "error": str(exc), "mode": gov.mode,
                                            "username": username[:64]}, status_code=401)
            target = "/account/password" if user.must_change_password else _safe_next(next)
            resp = RedirectResponse(target, status_code=303)
            _cookie(resp, token)
            return resp
        finally:
            session.close()

    @app.post("/logout")
    def logout(request: Request):
        session = session_factory()
        try:
            sign_out(session, request.cookies.get(COOKIE))
        finally:
            session.close()
        resp = RedirectResponse("/login", status_code=303)
        _cookie(resp, None)
        return resp

    def _me() -> SignedIn:
        who = SIGNED_IN.get()
        if who is None:
            raise HTTPException(status_code=401, detail="sign in first")
        return who

    @app.get("/account/password", response_class=HTMLResponse)
    def password_page(request: Request, error: str | None = None, note: str | None = None) -> HTMLResponse:
        who = _me()
        return templates.TemplateResponse(request, "account_password.html", {
            "principal": who.principal, "mode": gov.mode, "error": error, "note": note,
            "forced": who.must_change_password, "min_len": gov.min_password_length, "nav": "account"})

    @app.post("/account/password")
    def password_change(current: str = Form(""), new: str = Form(""), confirm: str = Form("")):
        who = _me()
        if new != confirm:
            return RedirectResponse("/account/password?error=" + quote("the two new passwords differ"), 303)
        session = session_factory()
        try:
            user = get_user(session, who.principal.name)
            try:
                change_password(session, gov, user, current, new)
            except AuthError as exc:
                return RedirectResponse("/account/password?error=" + quote(str(exc)), 303)
        finally:
            session.close()
        return RedirectResponse("/?note=" + quote("password changed"), 303)

    # -- user administration (permission 'admin') -------------------------------------
    def _admin() -> SignedIn:
        who = _me()
        if "admin" not in gov.roles.get(who.principal.role, ()):
            raise HTTPException(status_code=403, detail="only an administrator manages accounts")
        return who

    @app.get("/admin/users", response_class=HTMLResponse)
    def users_page(request: Request, error: str | None = None, note: str | None = None) -> HTMLResponse:
        who = _admin()
        from sqlalchemy import select

        from ..db.models import UserAccount

        session = session_factory()
        try:
            users = list(session.execute(select(UserAccount).order_by(UserAccount.username)).scalars())
            events = recent_events(session, 50)
            return templates.TemplateResponse(request, "admin_users.html", {
                "users": users, "events": events, "roles": sorted(gov.roles), "principal": who.principal,
                "mode": gov.mode, "error": error, "note": note, "min_len": gov.min_password_length,
                "nav": "users"})
        finally:
            session.close()

    def _users_action(fn):
        who = _admin()
        session = session_factory()
        try:
            note = fn(session, who.principal.name)
        except AuthError as exc:
            return RedirectResponse("/admin/users?error=" + quote(str(exc)), 303)
        finally:
            session.close()
        return RedirectResponse("/admin/users?note=" + quote(note), 303)

    def _user(session, username):
        u = get_user(session, username)
        if u is None:
            raise AuthError(f"no user {username!r}")
        return u

    @app.post("/admin/users")
    def users_create(username: str = Form(""), role: str = Form(""), password: str = Form(""),
                     display_name: str = Form("")):
        return _users_action(lambda s, actor: (create_user(
            s, gov, username=username, role=role, password=password, actor=actor, display_name=display_name)
            and f"user {username.strip().lower()} created — they choose their own password at first sign-in"))

    @app.post("/admin/users/{username}/role")
    def users_role(username: str, role: str = Form("")):
        return _users_action(lambda s, actor: (set_role(s, gov, _user(s, username), role, actor=actor)
                                               or f"{username} is now {role}"))

    @app.post("/admin/users/{username}/active")
    def users_active(username: str, active: str = Form("")):
        on = active == "1"
        return _users_action(lambda s, actor: (set_active(s, gov, _user(s, username), on, actor=actor)
                                               or f"{username} {'enabled' if on else 'disabled'}"))

    @app.post("/admin/users/{username}/reset")
    def users_reset(username: str, password: str = Form("")):
        return _users_action(lambda s, actor: (reset_password(s, gov, _user(s, username), password, actor=actor)
                                               or f"temporary password set for {username}"))
