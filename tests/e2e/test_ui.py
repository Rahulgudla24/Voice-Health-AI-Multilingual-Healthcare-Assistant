"""End-to-end UI tests: chat flows, voice (fake mic + mock ASR), uploads, emergency, language switching, responsive + a11y."""
import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fixtures"))
import make_docs  # noqa: E402

from tests.e2e.helpers import audit, no_horizontal_scroll  # noqa: E402

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("vp", ["mobile", "tablet", "desktop"])
def test_text_consultation_each_viewport(make_session, vp):
    s = make_session(vp)
    page = s.open()
    s.shot(f"{vp}_1_start")
    assert page.inner_text("#disclaimer-text").strip()                       # disclaimer always visible
    s.send("I have had fever and a sore throat for two days")
    s.answer_until_result()
    s.shot(f"{vp}_2_result")
    assert "Low" in page.inner_text(".sheet__level") or "Medium" in page.inner_text(".sheet__level")
    assert page.inner_text(".sheet").count("not a medical diagnosis") + page.inner_text(".sheet").count("not a diagnosis") >= 1
    assert no_horizontal_scroll(page)
    assert not s.errors, s.errors


def test_consent_blocks_until_accepted_and_is_remembered(make_session):
    s = make_session("mobile")
    page = s.page
    page.goto(s.base + "/app")
    page.wait_for_selector("#consent[open]")                                 # the dialog opens once the bootstrap request has answered
    page.keyboard.press("Escape")
    assert page.is_visible("#consent")                                       # cannot be dismissed
    page.click("#consent-ok")
    page.wait_for_selector("#log .msg")
    page.reload()
    page.wait_for_selector("#log .msg")
    assert not page.is_visible("#consent")


def test_emergency_banner_call_link_and_speech(make_session):
    s = make_session("mobile")
    page = s.open()
    s.send("I have severe chest pain and I cannot breathe")
    page.wait_for_selector(".emergency")
    s.shot("mobile_3_emergency")
    banner = page.locator(".emergency")
    assert banner.get_attribute("role") == "alert"
    assert page.get_attribute(".btn--call", "href") == "tel:112"
    assert "maps" in page.get_attribute(".emergency a[href^='http']", "href")
    assert page.get_attribute(".emergency a[href='tel:108']", "href")          # ambulance shown
    assert page.locator(".emergency a[href='tel:14416']").count() == 0         # mental-health line only for mental-health emergencies
    spoken = page.evaluate("window.__spoken")
    assert any("112" in x["text"] for x in spoken)                           # emergency is read aloud
    box = page.locator(".btn--call").bounding_box()
    assert box["height"] >= 44 and box["width"] >= 44
    assert not s.errors, s.errors


def test_language_detection_and_switching(make_session):
    s = make_session("tablet")
    page = s.open()
    s.send("எனக்கு இரண்டு நாட்களாக காய்ச்சல் உள்ளது")
    page.wait_for_function("document.documentElement.lang === 'ta'")
    assert "தமிழ்" in page.inner_text("#lang-chip-text")
    s.shot("tablet_4_tamil")
    last = page.locator(".msg--assistant .msg__text").last.inner_text()
    assert any("஀" <= ch <= "௿" for ch in last)                    # reply is in Tamil script
    s.send("मुझे बुखार है और सिरदर्द")
    page.wait_for_function("document.documentElement.lang === 'hi'")
    # one-tap manual override
    page.click("#lang-chip")
    page.click("#lang-list button[lang='te']")
    page.wait_for_function("document.documentElement.lang === 'te'")
    s.send("I have a cough")                                                  # locked: stays Telugu
    page.wait_for_timeout(500)
    assert page.evaluate("document.documentElement.lang") == "te"
    assert not s.errors, s.errors


def test_voice_with_fake_microphone_and_mock_asr(make_session):
    s = make_session("mobile")
    page = s.open()
    s.queue_transcript("मुझे दो दिनों से बुखार है", "hi", 0.9)
    page.click("#mic")
    page.wait_for_selector("#rec:not([hidden])")
    assert page.get_attribute("#mic", "aria-pressed") == "true"
    s.shot("mobile_5_recording")
    page.wait_for_timeout(2600)
    assert page.inner_text("#rec-time") != "0:00"                             # timer runs
    page.click("#mic")
    page.wait_for_function("document.documentElement.lang === 'hi'", timeout=15000)
    assert "बुखार" in page.locator(".msg--user .msg__text").last.inner_text()
    assert not s.errors, s.errors


def test_low_confidence_transcript_can_be_edited(make_session):
    s = make_session("desktop")
    page = s.open()
    s.queue_transcript("uh fev and", "en", 0.2)
    page.click("#mic")
    page.wait_for_timeout(2600)                                               # Chrome's fake mic beeps once a second
    page.click("#mic")
    page.wait_for_selector("#confirm-dlg[open]", timeout=15000)
    assert page.input_value("#confirm-text")
    page.fill("#confirm-text", "I have a fever and a headache")
    page.click("#confirm-form button[type=submit]")
    page.wait_for_selector(".msg--user")
    assert "fever" in page.locator(".msg--user .msg__text").last.inner_text()


def test_microphone_denied_falls_back_to_text(browser, server):
    from tests.e2e.conftest import Session
    s = Session(browser, server, "mobile")
    s.ctx.clear_permissions()
    s.ctx.add_init_script("navigator.mediaDevices.getUserMedia = () => Promise.reject(Object.assign(new Error('x'), {name: 'NotAllowedError'}));")
    page = s.open()
    page.click("#mic")
    page.wait_for_selector(".toast--error")
    assert page.evaluate("document.activeElement.id") == "msg"                # focus moves to the text box
    s.send("I have a cough")
    page.wait_for_selector(".msg--user")
    s.close()


def test_document_upload_review_and_effect(make_session, tmp_path):
    s = make_session("desktop")
    page = s.open()
    s.send("I feel very tired and weak")
    page.wait_for_selector("#chips button")
    pdf = tmp_path / "labs.pdf"
    pdf.write_bytes(make_docs.make_pdf(make_docs.report_lines(labs=[("Potassium", "6.9", "mmol/L", "3.5 - 5.1", "H")])))
    page.set_input_files("#file-input", str(pdf))
    page.wait_for_selector(".findings", timeout=15000)
    s.shot("desktop_6_findings")
    assert "Potassium" in page.inner_text(".findings")
    assert page.is_visible(".findings .flagbadge")
    page.click("#assess-btn")
    page.wait_for_selector(".sheet")
    before = page.inner_text(".sheet__level")
    # tick potassium explicitly, then use the findings
    row = page.locator(".frow", has_text="Potassium")
    row.locator("input[type=checkbox]").check()
    page.click(".findings__actions .btn--primary")
    page.wait_for_selector(".emergency", timeout=15000)
    assert "High" in page.inner_text(".sheet__level")
    assert before != page.inner_text(".sheet__level")                          # the confirmed finding changed the outcome
    s.shot("desktop_7_after_findings")
    page.click(".docitem .btn--quiet")                                         # remove document
    page.wait_for_function("document.querySelectorAll('.docitem').length === 0")
    assert not s.errors, s.errors


def test_bad_upload_shows_friendly_error(make_session, tmp_path):
    s = make_session("mobile")
    page = s.open()
    bad = tmp_path / "fake.pdf"
    bad.write_bytes(b"MZ not a pdf")
    page.set_input_files("#file-input", str(bad))
    page.wait_for_selector(".docitem__status.is-failed", timeout=10000)
    assert page.inner_text(".docitem__status.is-failed").strip()
    s.send("I have a cough")                                                  # the consultation continues
    page.wait_for_selector(".msg--user")


def test_keyboard_only_flow(make_session):
    s = make_session("desktop")
    page = s.open()
    page.focus("#msg")
    page.keyboard.type("I have a headache")
    page.keyboard.press("Enter")
    page.wait_for_selector("#chips button")
    for _ in range(8):                                                        # chips sit before the composer in tab order
        page.keyboard.press("Shift+Tab")
        if page.evaluate("document.activeElement.closest('#chips') !== null"):
            break
    assert page.evaluate("document.activeElement.closest('#chips') !== null")
    outline = page.evaluate("getComputedStyle(document.activeElement).outlineStyle + ' ' + getComputedStyle(document.activeElement).outlineWidth")
    assert "none" not in outline                                              # visible focus ring
    page.keyboard.press("Enter")
    page.wait_for_selector(".msg--user >> nth=1")
    # skip link
    page.reload()
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.className") == "skip"


def test_text_size_theme_and_history(make_session):
    s = make_session("mobile", dark=True)
    page = s.open()
    s.send("I have a cough")
    page.wait_for_selector("#chips button")
    page.click("#menu-btn")
    before = page.evaluate("parseFloat(getComputedStyle(document.documentElement).fontSize)")
    page.click("#size-up")
    assert page.evaluate("parseFloat(getComputedStyle(document.documentElement).fontSize)") > before
    page.click("[data-theme-set=light]")
    assert page.evaluate("document.documentElement.dataset.theme") == "light"
    s.shot("mobile_8_menu")
    page.click("#menu-dlg [data-close]")
    page.goto(s.base + "/history")
    page.wait_for_selector("#hist li")
    s.shot("mobile_9_history")
    assert "cough" in page.inner_text("#hist").lower()
    page.click("#hist .btn--danger")
    page.click("#ask-yes")
    page.wait_for_selector("#hist-empty:not([hidden])")
    assert not s.errors, s.errors


@pytest.mark.parametrize("vp", ["mobile", "tablet", "desktop"])
@pytest.mark.parametrize("dark", [False, True])
def test_accessibility_audit(make_session, vp, dark):
    s = make_session(vp, dark=dark)
    page = s.open()
    found = audit(page)
    assert not found, found
    s.send("I have had fever and a sore throat for two days")
    s.answer_until_result()
    found = audit(page)
    s.shot(f"{vp}_{'dark' if dark else 'light'}_a11y")
    assert not found, found


def test_reduced_motion_respected(make_session):
    s = make_session("mobile", reduced_motion=True)
    page = s.open()
    assert page.evaluate("getComputedStyle(document.querySelector('.rec__dot')).animationName") == "none"


def test_print_summary_page(make_session):
    s = make_session("desktop")
    page = s.open()
    s.send("I have had a fever and a sore throat for two days")
    s.answer_until_result()
    href = page.get_attribute(".sheet__actions a", "href")
    page.goto(s.base + href)
    assert page.inner_text("h1").strip() and "diagnosis" in page.inner_text("main").lower()
    page.emulate_media(media="print")
    assert not page.is_visible(".doc__bar")
    s.shot("desktop_10_summary")


def test_csp_enforced_no_violations(make_session):
    """Runs with the browser enforcing the real CSP (no bypass): any inline script/style would log a violation."""
    s = make_session("mobile", bypass_csp=False)
    page = s.open()
    page.fill("#msg", "I have a cough")
    page.press("#msg", "Enter")
    page.wait_for_selector("#chips button")
    page.click("#menu-btn")
    page.wait_for_selector("#menu-dlg[open]")
    assert not [e for e in s.errors if "Content Security Policy" in e or "Refused" in e], s.errors
    assert not s.errors, s.errors


def test_audit_detects_known_violations(make_session):
    """Guards the guard: the built-in audit must flag deliberately bad markup."""
    s = make_session("mobile")
    page = s.open()
    page.evaluate("""() => {
      const d = document.createElement('div');
      d.innerHTML = '<button id="bad1"></button><img id="bad2" src="data:,"><p id="bad3" style="color:#ccc;background:#fff">low contrast</p>' +
                    '<button id="bad4" style="width:20px;height:20px">x</button>';
      document.body.append(d);
    }""")
    rules = {v["rule"] for v in audit(page)}
    assert {"accessible-name", "img-alt", "color-contrast", "target-size"} <= rules, rules


@pytest.mark.parametrize("dark", [False, True])
def test_accessibility_history_and_summary(make_session, dark):
    s = make_session("mobile", dark=dark)
    page = s.open()
    s.send("I have had a fever and a sore throat for two days")
    s.answer_until_result()
    href = page.get_attribute(".sheet__actions a", "href")
    page.goto(s.base + "/history")
    page.wait_for_selector("#hist li")
    assert not audit(page), audit(page)
    page.goto(s.base + href)
    assert not audit(page), audit(page)
