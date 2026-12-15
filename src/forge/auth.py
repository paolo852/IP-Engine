"""Personal accounts for the web UI (T33).

* Passwords are stored as salted scrypt hashes (standard library only); a wrong
  username costs the same time as a wrong password, so names cannot be probed.
* A sign-in is a random token in an HttpOnly cookie; only its SHA-256 is stored, so
  a copy of the database does not contain usable sessions. Signing out, disabling
  the account, changing its role or resetting its password revokes its sessions.
* After ``max_failed_logins`` wrong passwords the account is locked for
  ``lockout_minutes`` (governance.yaml). New and reset accounts must choose their
  own password at first sign-in.
* Every sign-in, failure, lockout, sign-out and account change is written to the
  access log (auth_event) with who did it. No IP address, no e-mail, no password.

The role is one of governance.yaml's roles: the permissions themselves stay in config.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import GovernanceConfig
from .db.models import AuthEvent, UserAccount, UserSession
from .governance import Principal

COOKIE = "forge_session"
_N, _R, _P = 2 ** 14, 8, 1
_USERNAME = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", re.I)


class AuthError(Exception):
    """Sign-in or account change refused; the message is safe to show."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(d: datetime | None) -> datetime | None:
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


# -- passwords -----------------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    b64 = base64.b64encode
    return f"scrypt${_N}${_R}${_P}${b64(salt).decode()}${b64(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(digest)))
        return hmac.compare_digest(got, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


_DUMMY = hash_password(secrets.token_hex(8))  # verified against when the username is unknown


def check_password_rules(password: str, gov: GovernanceConfig, *, username: str = "") -> None:
    if len(password) < gov.min_password_length:
        raise AuthError(f"the password needs at least {gov.min_password_length} characters")
    if username and username.lower() in password.lower():
        raise AuthError("the password must not contain the username")
    if len(set(password)) < 5:
        raise AuthError("the password is too repetitive")


# -- the log -------------------------------------------------------------------------
def log_event(session: Session, username: str, event: str, actor: str, detail: str | None = None) -> None:
    session.add(AuthEvent(username=username[:64], event=event, actor=actor[:128], detail=detail))


# -- accounts ------------------------------------------------------------------------
def normalise_username(username: str) -> str:
    u = (username or "").strip().lower()
    if not _USERNAME.match(u) or _EMAIL.search(u):
        raise AuthError("username: 2–64 lower-case letters, digits, dot, dash or underscore (not an e-mail)")
    return u


def _check_role(role: str, gov: GovernanceConfig) -> str:
    if role not in gov.roles:
        raise AuthError(f"unknown role {role!r}; roles are {', '.join(sorted(gov.roles))}")
    return role


def create_user(session: Session, gov: GovernanceConfig, *, username: str, role: str, password: str,
                actor: str, display_name: str | None = None, must_change: bool = True) -> UserAccount:
    username = normalise_username(username)
    _check_role(role, gov)
    if display_name and _EMAIL.search(display_name):
        raise AuthError("no e-mail address in the display name")
    check_password_rules(password, gov, username=username)
    if session.execute(select(UserAccount).where(UserAccount.username == username)).scalars().first():
        raise AuthError(f"user {username!r} already exists")
    u = UserAccount(username=username, role=role, password_hash=hash_password(password), active=True,
                    must_change_password=must_change, failed_logins=0, created_by=actor,
                    display_name=(display_name or "").strip() or None)
    session.add(u)
    log_event(session, username, "user_created", actor, f"role {role}")
    session.commit()
    return u


def get_user(session: Session, username: str) -> UserAccount | None:
    return session.execute(select(UserAccount).where(
        UserAccount.username == (username or "").strip().lower())).scalars().first()


def _revoke_all(session: Session, user: UserAccount) -> None:
    for s in session.execute(select(UserSession).where(UserSession.user_id == user.id,
                                                       UserSession.revoked_at.is_(None))).scalars():
        s.revoked_at = _now()


def _active_admins(session: Session, gov: GovernanceConfig) -> int:
    admin_roles = [r for r, perms in gov.roles.items() if "admin" in perms]
    return session.execute(select(func.count()).select_from(UserAccount).where(
        UserAccount.active.is_(True), UserAccount.role.in_(admin_roles))).scalar_one()


def _guard_last_admin(session: Session, gov: GovernanceConfig, user: UserAccount) -> None:
    if user.active and "admin" in gov.roles.get(user.role, ()) and _active_admins(session, gov) <= 1:
        raise AuthError("this is the last active administrator; create another one first")


def set_role(session: Session, gov: GovernanceConfig, user: UserAccount, role: str, *, actor: str) -> None:
    _check_role(role, gov)
    if role == user.role:
        return
    if "admin" not in gov.roles[role]:
        _guard_last_admin(session, gov, user)
    old, user.role = user.role, role
    _revoke_all(session, user)  # the new permissions apply from the next sign-in
    log_event(session, user.username, "role_changed", actor, f"{old} -> {role}")
    session.commit()


def set_active(session: Session, gov: GovernanceConfig, user: UserAccount, active: bool, *, actor: str) -> None:
    if active == user.active:
        return
    if not active:
        _guard_last_admin(session, gov, user)
        _revoke_all(session, user)
    user.active = active
    if active:
        user.failed_logins, user.locked_until = 0, None
    log_event(session, user.username, "enabled" if active else "disabled", actor)
    session.commit()


def reset_password(session: Session, gov: GovernanceConfig, user: UserAccount, password: str, *,
                   actor: str) -> None:
    """An administrator sets a temporary password; the user must change it at sign-in."""
    check_password_rules(password, gov, username=user.username)
    user.password_hash, user.must_change_password = hash_password(password), True
    user.failed_logins, user.locked_until = 0, None
    _revoke_all(session, user)
    log_event(session, user.username, "password_reset", actor)
    session.commit()


def change_password(session: Session, gov: GovernanceConfig, user: UserAccount, current: str, new: str) -> None:
    if not verify_password(current, user.password_hash):
        raise AuthError("the current password is not right")
    if current == new:
        raise AuthError("choose a password different from the current one")
    check_password_rules(new, gov, username=user.username)
    user.password_hash, user.must_change_password = hash_password(new), False
    log_event(session, user.username, "password_changed", user.username)
    session.commit()


# -- sign-in -------------------------------------------------------------------------
def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def sign_in(session: Session, gov: GovernanceConfig, username: str, password: str, *,
            now: datetime | None = None) -> tuple[UserAccount, str]:
    """Return (user, token) or raise AuthError with one message for every failure."""
    now = now or _now()
    refused = AuthError("wrong username or password")
    user = get_user(session, username)
    if user is None:
        verify_password(password, _DUMMY)  # same cost as a real check
        log_event(session, (username or "?").strip().lower()[:64] or "?", "login_failed", "anonymous",
                  "unknown username")
        session.commit()
        raise refused
    if _aware(user.locked_until) and _aware(user.locked_until) > now:
        verify_password(password, _DUMMY)
        log_event(session, user.username, "login_refused", "anonymous", "account locked")
        session.commit()
        raise AuthError("too many wrong passwords: the account is locked for a while; "
                        "an administrator can unlock it by resetting the password")
    if not verify_password(password, user.password_hash):
        user.failed_logins += 1
        detail = None
        if user.failed_logins >= gov.max_failed_logins:
            user.locked_until = now + timedelta(minutes=gov.lockout_minutes)
            user.failed_logins = 0
            detail = f"locked for {gov.lockout_minutes:g} minutes"
            log_event(session, user.username, "locked", "system", detail)
        log_event(session, user.username, "login_failed", "anonymous", "wrong password")
        session.commit()
        raise refused
    if not user.active:
        log_event(session, user.username, "login_refused", "anonymous", "account disabled")
        session.commit()
        raise refused
    token = secrets.token_urlsafe(32)
    session.add(UserSession(user_id=user.id, token_hash=_token_hash(token), created_at=now,
                            expires_at=now + timedelta(hours=gov.session_hours)))
    user.failed_logins, user.locked_until, user.last_login_at = 0, None, now
    log_event(session, user.username, "login", user.username)
    session.commit()
    return user, token


@dataclass
class SignedIn:
    principal: Principal
    user_id: object
    must_change_password: bool
    display_name: str | None
    is_admin: bool = False  # set by the web middleware from governance.yaml


def resolve(session: Session, token: str | None, *, now: datetime | None = None) -> SignedIn | None:
    """The signed-in user behind a cookie token, or None (expired, revoked, disabled)."""
    if not token:
        return None
    now = now or _now()
    row = session.execute(select(UserSession).where(UserSession.token_hash == _token_hash(token))).scalars().first()
    if row is None or row.revoked_at is not None or _aware(row.expires_at) <= now:
        return None
    user = row.user
    if not user.active:
        return None
    return SignedIn(principal=Principal(name=user.username, role=user.role), user_id=user.id,
                    must_change_password=user.must_change_password, display_name=user.display_name)


def sign_out(session: Session, token: str | None) -> None:
    if not token:
        return
    row = session.execute(select(UserSession).where(UserSession.token_hash == _token_hash(token))).scalars().first()
    if row is not None and row.revoked_at is None:
        row.revoked_at = _now()
        log_event(session, row.user.username, "logout", row.user.username)
        session.commit()


def bootstrap_admin(session: Session, gov: GovernanceConfig, username: str, password: str) -> UserAccount | None:
    """Create the first administrator only when there is no account at all."""
    if session.execute(select(func.count()).select_from(UserAccount)).scalar_one():
        return None
    admin_role = next((r for r, perms in gov.roles.items() if "admin" in perms), None)
    if admin_role is None:
        raise AuthError("governance.yaml has no role with the 'admin' permission")
    return create_user(session, gov, username=username, role=admin_role, password=password,
                       actor="bootstrap", must_change=True)


def recent_events(session: Session, limit: int = 100) -> list[AuthEvent]:
    return list(session.execute(select(AuthEvent).order_by(AuthEvent.at.desc()).limit(limit)).scalars())
