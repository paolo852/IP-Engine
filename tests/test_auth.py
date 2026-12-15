"""Personal accounts, sign-in and the production guard (T33)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import yaml
from fastapi.testclient import TestClient

from forge.auth import (
    COOKIE,
    AuthError,
    bootstrap_admin,
    create_user,
    get_user,
    hash_password,
    reset_password,
    resolve,
    set_active,
    set_role,
    sign_in,
    sign_out,
    verify_password,
)
from forge.config import ConfigError, LLMConfig, load_governance_config
from forge.db.base import make_session_factory
from forge.db.models import AuthEvent, UserSession
from forge.production import assert_can_start, blocking_problems, production_checks
from forge.web import create_app

PW = "correct horse battery"
BASE = yaml.safe_load(open("config/governance.yaml"))


def _gov_file(tmp_path, **changes):
    data = yaml.safe_load(yaml.safe_dump(BASE))
    data["auth"] = dict(data["auth"], mode="accounts")
    for k, v in changes.items():
        data[k] = dict(data.get(k) or {}, **v) if isinstance(v, dict) else v
    p = tmp_path / "governance.yaml"
    p.write_text(yaml.safe_dump(data))
    return p


@pytest.fixture()
def gov(tmp_path):
    return load_governance_config(_gov_file(tmp_path))


def _events(session):
    return [e.event for e in session.query(AuthEvent).order_by(AuthEvent.at).all()]


# -- passwords and accounts ----------------------------------------------------------
def test_password_hash_is_salted_and_verifies():
    a, b = hash_password(PW), hash_password(PW)
    assert a != b and a.startswith("scrypt$") and PW not in a
    assert verify_password(PW, a) and not verify_password(PW + "x", a)
    assert not verify_password(PW, "garbage") and not verify_password(PW, "md5$x$y$z$a$b")


def test_create_user_rules(session, gov):
    u = create_user(session, gov, username="Giulia.R", role="tto", password=PW, actor="admin")
    assert u.username == "giulia.r" and u.must_change_password and u.password_hash != PW
    for kwargs, msg in (
        (dict(username="giulia.r"), "already exists"),
        (dict(username="ana@uni.eu"), "username"),
        (dict(username="x"), "username"),
        (dict(username="ana", role="wizard"), "unknown role"),
        (dict(username="ana", password="short"), "at least 12"),
        (dict(username="ana", password="ana-long-password"), "must not contain the username"),
        (dict(username="ana", password="aaaaaaaaaaaaaaa"), "repetitive"),
        (dict(username="ana", display_name="Ana <ana@uni.eu>"), "e-mail"),
    ):
        args = dict(username="ana", role="tto", password=PW, actor="admin") | kwargs
        with pytest.raises(AuthError, match=msg):
            create_user(session, gov, **args)
    assert _events(session) == ["user_created"]


# -- sign-in -------------------------------------------------------------------------
def test_sign_in_lockout_and_sessions(session, gov):
    create_user(session, gov, username="ana", role="analyst", password=PW, actor="admin")
    user, token = sign_in(session, gov, "ANA", PW)
    who = resolve(session, token)
    assert who.principal.name == "ana" and who.principal.role == "analyst" and who.must_change_password
    stored = session.query(UserSession).one()
    assert stored.token_hash != token and len(stored.token_hash) == 64  # only the hash is kept
    for _ in range(gov.max_failed_logins):
        with pytest.raises(AuthError, match="wrong username or password"):
            sign_in(session, gov, "ana", "not the password")
    with pytest.raises(AuthError, match="locked"):  # even the right password, while locked
        sign_in(session, gov, "ana", PW)
    later = datetime.now(timezone.utc) + timedelta(minutes=gov.lockout_minutes + 1)
    sign_in(session, gov, "ana", PW, now=later)  # the lock expires
    with pytest.raises(AuthError, match="wrong username or password"):  # same message: no probing
        sign_in(session, gov, "nobody", PW)
    ev = _events(session)
    assert ev.count("locked") == 1 and "login_refused" in ev and ev.count("login") == 2
    # expiry and sign-out
    assert resolve(session, token, now=datetime.now(timezone.utc) + timedelta(hours=gov.session_hours + 1)) is None
    sign_out(session, token)
    assert resolve(session, token) is None and resolve(session, "forged") is None and resolve(session, None) is None


def test_account_changes_sign_out_and_last_admin_is_kept(session, gov):
    admin = create_user(session, gov, username="boss", role="admin", password=PW, actor="bootstrap")
    ana = create_user(session, gov, username="ana", role="analyst", password=PW, actor="boss")
    _, t1 = sign_in(session, gov, "ana", PW)
    set_role(session, gov, ana, "committee", actor="boss")
    assert resolve(session, t1) is None  # new permissions from the next sign-in
    _, t2 = sign_in(session, gov, "ana", PW)
    set_active(session, gov, ana, False, actor="boss")
    assert resolve(session, t2) is None
    with pytest.raises(AuthError, match="wrong username or password"):
        sign_in(session, gov, "ana", PW)
    set_active(session, gov, ana, True, actor="boss")
    reset_password(session, gov, ana, "a new temporary pass", actor="boss")
    assert get_user(session, "ana").must_change_password
    with pytest.raises(AuthError, match="last active administrator"):
        set_active(session, gov, admin, False, actor="boss")
    with pytest.raises(AuthError, match="last active administrator"):
        set_role(session, gov, admin, "viewer", actor="boss")
    assert {"role_changed", "disabled", "enabled", "password_reset"} <= set(_events(session))


def test_bootstrap_only_when_there_is_no_account(session, gov):
    u = bootstrap_admin(session, gov, "first", PW)
    assert u.role == "admin" and u.must_change_password
    assert bootstrap_admin(session, gov, "second", PW) is None


# -- config and production guard -----------------------------------------------------
def test_production_needs_accounts_and_eu(tmp_path):
    with pytest.raises(ConfigError, match="production_eu needs auth.mode 'accounts'"):
        load_governance_config(_gov_file(tmp_path, mode="production_eu", auth={"mode": "demo"}))
    gov = load_governance_config(_gov_file(tmp_path, mode="production_eu"))
    assert gov.secure_cookie  # forced in production
    us = LLMConfig(provider="anthropic", model="m", base_url=None, max_tokens=10, adaptive_thinking=False)
    with pytest.raises(RuntimeError, match="EU hosting enforced"):
        assert_can_start(gov, us, env={"FORGE_DATABASE_URL": "postgresql://x"})
    gov = load_governance_config(_gov_file(tmp_path, mode="production_eu", residency={"require_eu_hosting": True}))
    with pytest.raises(RuntimeError, match="LLM endpoint in the EU"):
        assert_can_start(gov, us, env={"FORGE_DATABASE_URL": "postgresql://x"})
    eu = LLMConfig(provider="anthropic", model="m", base_url="https://eu.gateway.example/anthropic",
                   max_tokens=10, adaptive_thinking=False)
    assert_can_start(gov, eu, env={"FORGE_DATABASE_URL": "postgresql://x"})  # starts
    checks = production_checks(gov, eu, env={"FORGE_DATABASE_URL": "postgresql://x"}, admins=0)
    assert blocking_problems(checks) == ["An administrator exists: 0 active administrator(s)"]
    assert any(c.ok is None and "DPA" in c.detail for c in checks)  # people confirm contracts
    dev = load_governance_config("config/governance.yaml")
    assert_can_start(dev, us)  # development is never blocked
    assert any("real data is not allowed" in p for p in blocking_problems(production_checks(dev, us, env={})))


def test_web_refuses_to_start_in_unready_production(engine, tmp_path):
    path = _gov_file(tmp_path, mode="production_eu")  # EU hosting not enforced
    with pytest.raises(RuntimeError, match="will not start"):
        create_app(session_factory=make_session_factory(engine), governance_path=str(path))


# -- web -----------------------------------------------------------------------------
@pytest.fixture()
def web(engine, session, tmp_path):
    gov = load_governance_config(_gov_file(tmp_path))
    app = create_app(session_factory=make_session_factory(engine), governance_path=str(_gov_file(tmp_path)))
    create_user(session, gov, username="boss", role="admin", password=PW, actor="bootstrap", must_change=False)
    create_user(session, gov, username="vera", role="viewer", password=PW, actor="boss", must_change=False)
    return TestClient(app)


def _login(c, user, pw=PW, next_="/"):
    return c.post("/login", data={"username": user, "password": pw, "next": next_}, follow_redirects=False)


def test_every_page_needs_a_sign_in(web):
    r = web.get("/portfolio", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/portfolio"
    assert web.get("/usefulness.json").status_code == 401
    assert web.post("/asset/00000000-0000-0000-0000-000000000000/decision", data={}).status_code == 401
    assert web.get("/healthz").status_code == 200 and web.get("/login").status_code == 200
    r = _login(web, "boss", "wrong password!")
    assert r.status_code == 401 and "wrong username or password" in r.text
    r = _login(web, "boss", next_="/portfolio")
    assert r.status_code == 303 and r.headers["location"] == "/portfolio"
    assert COOKIE in r.cookies and "httponly" in r.headers["set-cookie"].lower()
    page = web.get("/portfolio")
    assert page.status_code == 200 and "boss" in page.text and "Sign out" in page.text and "/admin/users" in page.text


def test_role_comes_from_the_account_not_the_environment(web, monkeypatch):
    monkeypatch.setenv("FORGE_ROLE", "admin")  # ignored in accounts mode
    _login(web, "vera")
    page = web.get("/portfolio")
    assert page.status_code == 200 and "vera" in page.text and "/admin/users" not in page.text
    assert web.get("/admin/users").status_code == 403
    r = web.post("/admin/users", data={"username": "x1", "role": "admin", "password": PW})
    assert r.status_code == 403


def test_cross_site_post_and_open_redirect_are_refused(web):
    _login(web, "boss")
    r = web.post("/logout", headers={"origin": "https://evil.example"}, follow_redirects=False)
    assert r.status_code == 403
    r = _login(web, "boss", next_="//evil.example/x")
    assert r.headers["location"] == "/"
    r = web.post("/logout", follow_redirects=False)
    assert r.status_code == 303
    assert web.get("/portfolio", follow_redirects=False).status_code == 303  # signed out


def test_admin_manages_users_and_first_sign_in_forces_a_new_password(web, session):
    _login(web, "boss")
    r = web.post("/admin/users", data={"username": "marco", "role": "tto", "password": "temporary-pass-1",
                                       "display_name": "Marco R."}, follow_redirects=False)
    assert r.status_code == 303 and "created" in r.headers["location"]
    page = web.get("/admin/users")
    assert "marco" in page.text and "must choose a password" in page.text and "Access log" in page.text
    bad = web.post("/admin/users", data={"username": "m@x.eu", "role": "tto", "password": PW},
                   follow_redirects=False)
    assert "error=" in bad.headers["location"]
    web.post("/logout")
    r = _login(web, "marco", "temporary-pass-1")
    assert r.headers["location"] == "/account/password"
    assert web.get("/portfolio", follow_redirects=False).headers["location"] == "/account/password"
    r = web.post("/account/password", data={"current": "temporary-pass-1", "new": "my own long pass",
                                            "confirm": "my own long pass"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/?note=")
    assert web.get("/portfolio").status_code == 200
    session.expire_all()
    assert not get_user(session, "marco").must_change_password
    assert "password_changed" in _events(session)


# -- CLI -----------------------------------------------------------------------------
def test_cli_users_and_production_check(session, monkeypatch, capsys):
    from forge.cli import main

    monkeypatch.setenv("FORGE_ADMIN_USER", "first")
    monkeypatch.setenv("FORGE_ADMIN_PASSWORD", PW)
    assert main(["user", "bootstrap"]) == 0 and "administrator first created" in capsys.readouterr().out
    assert main(["user", "bootstrap"]) == 0 and "nothing to do" in capsys.readouterr().out
    monkeypatch.setenv("FORGE_NEW_PASSWORD", "another long pass")
    assert main(["user", "add", "lia", "--role", "committee"]) == 0
    assert main(["user", "add", "lia", "--role", "committee"]) == 1  # already exists
    assert main(["user", "role", "lia", "--role", "viewer"]) == 0
    assert main(["user", "disable", "lia"]) == 0
    assert main(["user", "list"]) == 0
    out = capsys.readouterr().out
    assert "lia" in out and "disabled" in out and "viewer" in out
    assert main(["production-check"]) == 1  # the development config is not production
    out = capsys.readouterr().out
    assert "[FAIL] Mode" in out and "[TODO] LLM provider agreement" in out
