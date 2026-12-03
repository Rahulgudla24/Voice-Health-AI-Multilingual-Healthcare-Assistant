"""Accounts: register, sign in, sign out (``/api/auth``).  Credentials live in the database (``users`` table):

* e-mail and name are Fernet-encrypted; the e-mail is looked up through an HMAC blind index;
* passwords are scrypt hashes (never stored or logged in clear);
* the cookie session is rotated on every sign-in/out (no session fixation) and a fresh CSRF token is returned;
* sign-in is rate-limited per client address and locked per account after repeated failures;
* wrong e-mail and wrong password give the same answer in the same time (no account enumeration on sign-in).
"""
from __future__ import annotations

import logging

from flask import Blueprint, jsonify, session

from app import error_response, svc
from blueprints.api import account_id, body, public_user
from modules import i18n, security
from modules.storage import EmailTaken

log = logging.getLogger(__name__)
bp = Blueprint("auth", __name__, url_prefix="/api/auth")
KEEP = ("lang", "consent")                  # preferences that survive the session rotation


def _rotate(user_id: str | None) -> str:
    """Start a fresh cookie session for ``user_id`` (or signed out) and return its CSRF token."""
    keep = {k: session[k] for k in KEEP if k in session}
    session.clear()
    session.update(keep)
    if user_id:
        session["uid"] = user_id
        session["acct"] = True
        session.permanent = True
    return security.issue_csrf_token(session)


def _auth_payload(user_id: str | None):
    return jsonify({"user": public_user(user_id), "csrf": security.issue_csrf_token(session)})


@bp.get("/me")
def me():
    s = svc()
    return jsonify({"user": public_user(account_id()), "required": s.cfg.require_login})


@bp.post("/register")
def register():
    s = svc()
    b = body()
    name = security.clean_text(b.get("name"), 80).strip()
    email = security.normalize_email(b.get("email"))
    password = b.get("password")
    if not name:
        return error_response("name_required", 400)
    if not security.valid_email(email):
        return error_response("invalid_email", 400)
    problem = security.password_problem(password, email, name)
    if problem:
        return error_response("weak_password", 400, reason=problem)
    guest = session.get("uid") if security.valid_id(session.get("uid")) and not session.get("acct") else None
    pw_hash = security.hash_password(password)
    try:
        user_id = s.storage.create_account(email, name, pw_hash, adopt_user_id=guest)
    except EmailTaken:
        return error_response("email_taken", 409)
    _rotate(user_id)
    log.info("account registered")
    return _auth_payload(user_id), 201


@bp.post("/login")
def login():
    s = svc()
    b = body()
    email = security.normalize_email(b.get("email"))
    password = b.get("password")
    acct = s.storage.find_account(email) if security.valid_email(email) else None
    key = acct["key"] if acct else s.storage.email_index(email or "-")     # throttle unknown addresses too (no enumeration)
    wait = s.throttle.blocked_for(key)
    if wait:
        resp = error_response("login_locked", 429)
        resp.headers["Retry-After"] = str(wait)
        return resp
    ok = security.check_password(acct["pw_hash"] if acct else None, password if isinstance(password, str) else "")
    if not (acct and ok):
        s.throttle.failure(key)
        return error_response("invalid_credentials", 401)
    s.throttle.success(key)
    s.storage.record_login(acct["id"])
    _rotate(acct["id"])
    log.info("sign-in ok")
    return _auth_payload(acct["id"])


@bp.post("/logout")
def logout():
    _rotate(None)
    return _auth_payload(None)
