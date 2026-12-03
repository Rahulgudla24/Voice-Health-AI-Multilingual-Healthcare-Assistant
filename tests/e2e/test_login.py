"""Sign-in flow in a real browser, against a server with REQUIRE_LOGIN on (the production default)."""
import sqlite3

import pytest

from tests.e2e.conftest import Session
from tests.e2e.helpers import audit

pytestmark = pytest.mark.e2e
CRED = {"name": "Asha Kumar", "email": "asha@example.com", "password": "correct horse battery"}


def open_login(browser, base, viewport="mobile", **kw):
    s = Session(browser, base, viewport, **kw)
    s.page.goto(base + "/app")
    s.page.wait_for_selector("#auth-dlg[open]")
    return s


def register(s, cred=CRED):
    p = s.page
    p.click("#auth-switch")
    p.fill("#auth-name", cred["name"])
    p.fill("#auth-email", cred["email"])
    p.fill("#auth-pw", cred["password"])
    p.click("#auth-submit")


def finish_consent(s):
    s.page.wait_for_selector("#consent[open]")
    s.page.click("#consent-ok")
    s.page.wait_for_selector("#log .msg")


def test_login_screen_is_the_first_thing_and_blocks_the_app(browser, login_server):
    s = open_login(browser, login_server)
    p = s.page
    s.shot("login_1_signin")
    assert p.inner_text("#auth-h") == "Sign in"
    assert not p.is_visible("#consent")
    assert p.get_attribute("#auth-sos", "href") == "tel:112"                     # emergency number is reachable without signing in
    assert "112" in p.inner_text("#auth-sos")
    p.keyboard.press("Escape")
    assert p.is_visible("#auth-dlg")                                              # cannot be dismissed
    assert p.locator("#log .msg").count() == 0                                    # no consultation was started behind it
    assert not s.errors or all("401" in e for e in s.errors), s.errors
    s.close()


def test_register_then_consent_then_chat_and_account_is_in_the_database(browser, login_server):
    s = open_login(browser, login_server)
    register(s)
    finish_consent(s)
    s.send("I have a cough")
    s.page.wait_for_selector(".msg--user")
    s.shot("login_2_chat")
    s.page.click("#menu-btn")
    assert "Asha Kumar" in s.page.inner_text("#acct-name")
    assert "asha@example.com" not in s.page.content()                             # the full e-mail never reaches the page
    row = sqlite3.connect(login_server.cfg.database_path).execute("SELECT name_enc, email_enc, pw_hash FROM users WHERE email_hash IS NOT NULL").fetchone()
    assert row and row[2].startswith("scrypt:") and "Asha" not in row[0] and "example.com" not in row[1]
    s.close()


def test_sign_out_then_sign_in_again_keeps_history(browser, login_server):
    s = open_login(browser, login_server)
    register(s)
    finish_consent(s)
    s.send("I have a cough")
    s.page.wait_for_selector("#chips button")
    s.page.click("#menu-btn")
    s.page.click("#signout")
    s.page.wait_for_selector("#auth-dlg[open]")
    s.page.fill("#auth-email", CRED["email"].upper())
    s.page.fill("#auth-pw", CRED["password"])
    s.page.click("#auth-submit")
    s.page.wait_for_selector("#log .msg")                                         # consent was already given in this browser
    s.page.goto(login_server + "/history")
    s.page.wait_for_selector("#hist li")
    assert "cough" in s.page.inner_text("#hist").lower()
    s.close()


def test_wrong_password_and_validation_messages(browser, login_server):
    s = open_login(browser, login_server)
    p = s.page
    p.fill("#auth-email", "nobody")
    p.fill("#auth-pw", "x")
    p.click("#auth-submit")
    assert "valid email" in p.inner_text("#auth-err")
    assert p.get_attribute("#auth-email", "aria-invalid") == "true"
    p.fill("#auth-email", "nobody@example.com")
    p.click("#auth-submit")
    p.wait_for_function("document.querySelector('#auth-err').textContent.includes('not correct')")
    s.shot("login_3_error")
    assert p.is_visible("#auth-dlg") and p.get_attribute("#auth-err", "role") == "alert"
    p.click("#auth-switch")
    p.fill("#auth-name", "N")
    p.fill("#auth-pw", "short")
    p.click("#auth-submit")
    assert "8 characters" in p.inner_text("#auth-err")
    s.close()


def test_duplicate_email_is_explained(browser, login_server):
    s1 = open_login(browser, login_server)
    register(s1)
    finish_consent(s1)
    s2 = open_login(browser, login_server)
    register(s2)
    s2.page.wait_for_function("document.querySelector('#auth-err').textContent.includes('already exists')")
    s1.close(), s2.close()


def test_password_toggle(browser, login_server):
    s = open_login(browser, login_server)
    p = s.page
    p.fill("#auth-pw", "abc")
    assert p.get_attribute("#auth-pw", "type") == "password"
    p.check("#auth-toggle")
    assert p.get_attribute("#auth-pw", "type") == "text" and p.inner_text("#auth-toggle-text") == "Hide password"
    p.uncheck("#auth-toggle")
    assert p.get_attribute("#auth-pw", "type") == "password"
    s.close()


def test_login_screen_can_be_switched_to_tamil(browser, login_server):
    s = open_login(browser, login_server, locale="en-US")
    p = s.page
    p.select_option("#auth-lang", "ta")
    p.wait_for_function("document.querySelector('#auth-h').textContent !== 'Sign in'")
    assert p.inner_text("#auth-h") == "உள்நுழைக"
    assert any("஀" <= ch <= "௿" for ch in p.inner_text("#auth-sos"))
    p.fill("#auth-email", "nobody@example.com")
    p.fill("#auth-pw", "whatever1")
    p.click("#auth-submit")
    p.wait_for_function("document.querySelector('#auth-err').textContent.length > 0")
    assert "தவறானது" in p.inner_text("#auth-err")                                  # the server's error arrives in Tamil too
    s.shot("login_4_tamil")
    s.close()


def test_history_page_requires_sign_in(browser, login_server):
    s = Session(browser, login_server, "mobile")
    s.page.goto(login_server + "/history")
    s.page.wait_for_url(login_server + "/app")
    s.page.wait_for_selector("#auth-dlg[open]")
    s.close()


def test_delete_account_from_the_menu(browser, login_server):
    s = open_login(browser, login_server)
    register(s)
    finish_consent(s)
    s.page.click("#menu-btn")
    s.page.click("#delete-all")
    assert "account" in s.page.inner_text("#ask-h").lower()
    s.page.click("#ask-yes")
    s.page.wait_for_selector("#auth-dlg[open]", timeout=8000)
    s.page.fill("#auth-email", CRED["email"])
    s.page.fill("#auth-pw", CRED["password"])
    s.page.click("#auth-submit")
    s.page.wait_for_function("document.querySelector('#auth-err').textContent.includes('not correct')")
    n = sqlite3.connect(login_server.cfg.database_path).execute("SELECT COUNT(*) FROM users WHERE email_hash IS NOT NULL").fetchone()[0]
    assert n == 0
    s.close()


def test_login_page_with_csp_enforced_has_no_violations(browser, login_server):
    s = Session(browser, login_server, "mobile", bypass_csp=False)
    s.page.goto(login_server + "/app")
    s.page.wait_for_selector("#auth-dlg[open]")
    s.page.click("#auth-switch")
    s.page.fill("#auth-email", "a@b.co")
    s.page.fill("#auth-pw", "x")
    s.page.click("#auth-submit")
    s.page.wait_for_timeout(300)
    assert not [e for e in s.errors if "Content Security Policy" in e or "Refused" in e or "pageerror" in e], s.errors
    s.close()


def test_password_field_keeps_a_usable_width(browser, login_server):
    for vp in ("mobile", "desktop"):
        for locale in ("en-US", "ta-IN"):
            s = open_login(browser, login_server, vp, locale=locale)
            box = s.page.locator("#auth-pw").bounding_box()
            dlg = s.page.locator("#auth-form").bounding_box()
            assert box["width"] >= dlg["width"] * 0.8 and box["height"] >= 44, (vp, locale, box, dlg)
            cb = s.page.locator("#auth-toggle").bounding_box()
            assert cb["width"] <= 32 and cb["height"] <= 32, cb                        # a checkbox, not a giant square
            assert s.page.locator("#auth-toggle-text").is_visible()
            s.close()


@pytest.mark.parametrize("dark", [False, True])
@pytest.mark.parametrize("vp", ["mobile", "desktop"])
def test_login_dialog_accessibility(browser, login_server, vp, dark):
    s = open_login(browser, login_server, vp, dark=dark)
    s.page.click("#auth-switch")
    found = audit(s.page)
    s.shot(f"login_{vp}_{'dark' if dark else 'light'}")
    assert not found, found
    s.close()
