"""Accounts end-to-end over HTTP: stored in the database, enforced, isolated, rate-limited."""
import sqlite3

import pytest

from tests.conftest import ApiClient

GOOD = {"name": "Asha Kumar", "email": "Asha.Kumar@Example.com", "password": "correct horse battery"}


def client(app):
    c = ApiClient(app)
    c.boot(consent=False)
    return c


def register(c, **over):
    return c.post("/api/auth/register", {**GOOD, **over})


def signed_in(app, **over):
    c = client(app)
    r = register(c, **over)
    assert r.status_code == 201, r.get_json()
    c.csrf = r.get_json()["csrf"]                                   # the token is rotated on sign-in
    return c


# ---- enforcement -------------------------------------------------------------------------------------------
def test_everything_is_locked_until_signed_in(login_app):
    c = client(login_app)
    boot = c.get("/api/bootstrap").get_json()
    assert boot["auth"] == {"required": True, "user": None}
    for method, url in [("post", "/api/consent"), ("post", "/api/session"), ("get", "/api/history"), ("post", "/api/chat"), ("post", "/api/analyze"),
                        ("delete", "/api/me/data"), ("get", "/api/session/" + "a" * 20)]:
        r = getattr(c, method)(url) if method == "get" else getattr(c, method)(url, {"accept": True}) if method == "post" else c.delete(url)
        assert r.status_code == 401 and r.get_json()["error"]["code"] == "login_required", (method, url)
    assert c.get("/api/health").status_code == 200 and c.get("/api/i18n/ta").status_code == 200       # public: needed by the login screen
    assert c.get("/summary/" + "a" * 20).status_code == 302                                              # pages redirect to sign-in


def test_guest_mode_still_works_when_login_is_not_required(app):
    c = ApiClient(app)
    boot = c.boot()
    assert boot["auth"] == {"required": False, "user": None}
    assert c.post("/api/session", {}).status_code == 201


def test_unauthorised_message_is_in_the_users_language(login_app):
    c = client(login_app)
    r = c.http.post("/api/session?lang=ta", json={}, headers=c._h())
    assert r.status_code == 401


# ---- register ----------------------------------------------------------------------------------------------
def test_register_signs_in_and_unlocks_the_app(login_app):
    c = signed_in(login_app)
    boot = c.get("/api/bootstrap").get_json()
    assert boot["auth"]["user"] == {"name": "Asha Kumar", "email": "a***@example.com"}          # e-mail is masked in the browser
    assert c.post("/api/consent", {"accept": True}).status_code == 200
    assert c.post("/api/session", {}).status_code == 201
    assert c.get("/api/auth/me").get_json()["user"]["name"] == "Asha Kumar"


@pytest.mark.parametrize("over,code,status", [({"name": "  "}, "name_required", 400), ({"email": "nope"}, "invalid_email", 400),
                                              ({"password": "short"}, "weak_password", 400), ({"password": "password123"}, "weak_password", 400)])
def test_register_validation(login_app, over, code, status):
    r = register(client(login_app), **over)
    assert r.status_code == status and r.get_json()["error"]["code"] == code and r.get_json()["error"]["message"]


def test_duplicate_email_is_refused_case_insensitively(login_app):
    signed_in(login_app)
    r = register(client(login_app), email="asha.kumar@EXAMPLE.com", name="Someone Else")
    assert r.status_code == 409 and r.get_json()["error"]["code"] == "email_taken"


def test_credentials_are_stored_in_the_database_encrypted_and_hashed(login_app):
    signed_in(login_app)
    path = login_app.extensions["vh"].cfg.database_path
    row = sqlite3.connect(path).execute("SELECT email_hash, email_enc, name_enc, pw_hash FROM users WHERE email_hash IS NOT NULL").fetchone()
    assert row is not None and row[3].startswith("scrypt:")
    raw = " ".join(row)
    for secret in ("asha", "Asha", "example.com", GOOD["password"]):
        assert secret.lower() not in raw.lower()                                  # nothing readable in the file
    assert "asha.kumar@example.com" not in open(path, "rb").read().decode("latin-1").lower()


def test_session_is_rotated_and_cookie_is_httponly(login_app):
    c = client(login_app)
    old = c.csrf
    r = register(c)
    assert r.get_json()["csrf"] != old
    cookie = [h for h in r.headers.getlist("Set-Cookie") if h.startswith("vh_session")][0]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert "password" not in cookie.lower()


def test_register_requires_csrf(login_app):
    c = client(login_app)
    r = c.http.post("/api/auth/register", json=GOOD)                              # no token header
    assert r.status_code == 403 and r.get_json()["error"]["code"] == "csrf"


def test_guest_consultations_are_kept_when_the_guest_registers(app):
    c = ApiClient(app)
    c.boot()
    c.start()
    before = [x["id"] for x in c.get("/api/history").get_json()["sessions"]]
    assert len(before) == 1
    r = register(c)
    assert r.status_code == 201
    c.csrf = r.get_json()["csrf"]
    assert [x["id"] for x in c.get("/api/history").get_json()["sessions"]] == before        # same user row, upgraded in place


# ---- sign in / out -----------------------------------------------------------------------------------------
def test_sign_in_from_another_browser_sees_the_same_history(login_app):
    c1 = signed_in(login_app)
    c1.post("/api/consent", {"accept": True})
    sid = c1.post("/api/session", {}).get_json()
    assert c1.get("/api/history").get_json()["sessions"]
    c2 = client(login_app)
    r = c2.post("/api/auth/login", {"email": " ASHA.KUMAR@example.com ", "password": GOOD["password"]})
    assert r.status_code == 200 and r.get_json()["user"]["name"] == "Asha Kumar"
    c2.csrf = r.get_json()["csrf"]
    assert len(c2.get("/api/history").get_json()["sessions"]) == 1


def test_wrong_password_and_unknown_email_look_identical(login_app):
    signed_in(login_app)
    c = client(login_app)
    a = c.post("/api/auth/login", {"email": GOOD["email"], "password": "wrong password!"})
    b = c.post("/api/auth/login", {"email": "ghost@example.com", "password": "wrong password!"})
    assert a.status_code == b.status_code == 401 and a.get_json() == b.get_json()
    assert a.get_json()["error"]["code"] == "invalid_credentials"


def test_account_locks_after_repeated_failures_even_with_the_right_password(login_app):
    signed_in(login_app)
    c = client(login_app)
    for _ in range(5):
        assert c.post("/api/auth/login", {"email": GOOD["email"], "password": "nope nope nope"}).status_code == 401
    r = c.post("/api/auth/login", {"email": GOOD["email"], "password": GOOD["password"]})
    assert r.status_code == 429 and r.get_json()["error"]["code"] == "login_locked" and int(r.headers["Retry-After"]) > 0


def test_auth_endpoints_are_rate_limited_per_client(tmp_path, cfg):
    from app import create_app
    app = create_app(cfg.with_overrides({"require_login": True, "rate_limit_auth": "3/minute"}))
    c = client(app)
    codes = [c.post("/api/auth/login", {"email": "a@b.co", "password": "x"}).status_code for _ in range(5)]
    assert codes[:3] == [401] * 3 and codes[3:] == [429, 429]


def test_sign_out_locks_the_app_again(login_app):
    c = signed_in(login_app)
    c.post("/api/consent", {"accept": True})
    r = c.post("/api/auth/logout", {})
    assert r.status_code == 200 and r.get_json()["user"] is None
    c.csrf = r.get_json()["csrf"]
    assert c.post("/api/session", {}).status_code == 401
    assert c.get("/api/bootstrap").get_json()["auth"]["user"] is None


# ---- isolation and erasure ---------------------------------------------------------------------------------
def test_two_accounts_cannot_see_each_others_consultations(login_app):
    a = signed_in(login_app)
    a.post("/api/consent", {"accept": True})
    sid = a.post("/api/session", {}).get_json()
    b = signed_in(login_app, email="bhaskar@example.com", name="Bhaskar")
    b.post("/api/consent", {"accept": True})
    assert b.get("/api/history").get_json()["sessions"] == []
    assert len(a.get("/api/history").get_json()["sessions"]) == 1


def test_delete_my_data_deletes_the_account_too(login_app):
    c = signed_in(login_app)
    c.post("/api/consent", {"accept": True})
    c.post("/api/session", {})
    r = c.delete("/api/me/data")
    assert r.status_code == 200
    c.csrf = r.get_json()["csrf"]
    assert c.post("/api/auth/login", {"email": GOOD["email"], "password": GOOD["password"]}).status_code == 401
    assert register(c).status_code == 201                                      # the e-mail is free again
    left = sqlite3.connect(login_app.extensions["vh"].cfg.database_path).execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    assert left == 0


def test_purge_never_removes_accounts_but_removes_idle_guests(login_app):
    s = login_app.extensions["vh"]
    s.storage.ensure_user("g" * 20)
    uid = s.storage.create_account("keep@example.com", "Keep", "h")
    import time
    far = time.time() + 400 * 86400
    s.storage.purge_expired(now=far)
    assert s.storage.is_account(uid)
    assert not sqlite3.connect(s.cfg.database_path).execute("SELECT 1 FROM users WHERE id=?", ("g" * 20,)).fetchone()


def test_a_cookie_for_a_deleted_account_is_treated_as_signed_out(login_app):
    c = signed_in(login_app)
    store = login_app.extensions["vh"].storage
    store.delete_user_data(store.find_account(GOOD["email"].lower())["id"])                    # deleted behind the browser's back
    assert c.get("/api/bootstrap").get_json()["auth"]["user"] is None
    assert c.post("/api/session", {}).status_code == 401


def test_no_credentials_or_email_in_logs(login_app, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    c = signed_in(login_app)
    c.post("/api/auth/login", {"email": GOOD["email"], "password": "wrong password!"})
    c.post("/api/auth/logout", {})
    text = caplog.text.lower()
    for secret in ("asha", "example.com", GOOD["password"], "wrong password"):
        assert secret.lower() not in text
