"""Voice when the server cannot transcribe: the browser's own speech recognition takes over (scripted stub in headless Chromium)."""
import pytest

from tests.e2e.conftest import Session

pytestmark = pytest.mark.e2e


def open_chat(browser, base, **kw):
    s = Session(browser, base, "mobile", **kw)
    s.open()
    return s


def accept_language_prompt(p, code="auto"):
    """Browser recognition cannot identify a language, so the first tap asks which one will be spoken."""
    p.wait_for_selector("#lang-dlg[open]")
    assert "language" in p.inner_text("#lang-detected").lower()
    p.click(f"#lang-list button[lang={code}]" if code != "auto" else "#lang-list button:first-child")


def speak(s, text="I have a fever", confidence=0.92, error=None, wait=900, first=True):
    s.page.evaluate("([t, c, e]) => { window.__sttNext = {text: t, confidence: c, error: e}; }", [text, confidence, error])
    s.page.click("#mic")
    if first:
        accept_language_prompt(s.page)
    s.page.wait_for_selector("#rec:not([hidden])")
    s.page.wait_for_selector("#rec", state="hidden", timeout=15000)                  # hands-free: recognition ends by itself when the patient stops


def test_without_server_speech_engine_the_mic_uses_the_browser(browser, no_whisper_server):
    s = open_chat(browser, no_whisper_server, stt_stub=True)
    p = s.page
    assert p.get_attribute("#mic", "aria-disabled") is None
    p.evaluate("window.__sttNext = {text: 'I have a fever and a headache', confidence: 0.93}")
    p.click("#mic")
    accept_language_prompt(p)
    p.wait_for_selector("#rec:not([hidden])")
    p.wait_for_function("document.querySelector('#rec-live').textContent.includes('fever')")      # live interim text while speaking
    s.shot("voice_1_browser_listening")
    p.wait_for_selector(".msg--user")
    assert "fever" in p.locator(".msg--user .msg__text").last.inner_text()                      # confident: sent without an extra tap
    assert p.evaluate("window.__sttCalls")[0]["lang"] == "en-IN"
    assert "browser" in p.inner_text("#log").lower()                                            # the user is told which engine is in use
    assert not s.errors, s.errors
    s.close()


def test_browser_transcript_in_another_language_switches_the_conversation(browser, no_whisper_server):
    s = open_chat(browser, no_whisper_server, stt_stub=True)
    speak(s, "मुझे दो दिनों से बुखार है", 0.9)
    s.page.wait_for_function("document.documentElement.lang === 'hi'", timeout=10000)
    s.close()


def test_unsure_browser_transcript_is_confirmed_and_editable(browser, no_whisper_server):
    s = open_chat(browser, no_whisper_server, stt_stub=True)
    speak(s, "uh fever and", 0.4)
    s.page.wait_for_selector("#confirm-dlg[open]")
    assert s.page.input_value("#confirm-text") == "uh fever and"
    s.page.fill("#confirm-text", "I have a fever and a cough")
    s.page.click("#confirm-form button[type=submit]")
    s.page.wait_for_selector(".msg--user")
    assert "cough" in s.page.locator(".msg--user .msg__text").last.inner_text()
    s.close()


@pytest.mark.parametrize("err,expect", [("network", "internet"), ("not-allowed", "microphone"), ("language-not-supported", "not available")])
def test_browser_recognition_errors_are_explained(browser, no_whisper_server, err, expect):
    s = open_chat(browser, no_whisper_server, stt_stub=True)
    speak(s, error=err)
    s.page.wait_for_selector(".toast--error, .toast", timeout=8000)
    assert expect in s.page.inner_text("#toasts").lower()
    assert s.page.evaluate("document.activeElement.id") == "msg"                                # falls back to typing
    s.close()


def test_silence_twice_stops_the_voice_conversation_with_a_note(browser, no_whisper_server):
    """A quiet room must never keep a microphone open: one silence listens again, the second ends hands-free mode."""
    s = open_chat(browser, no_whisper_server, stt_stub=True)
    speak(s, error="no-speech", wait=100)
    s.page.wait_for_function("document.querySelector('#log').innerText.includes('stopped listening')", timeout=15000)
    assert s.page.evaluate("window.__sttCalls.length") == 2
    assert s.page.get_attribute("#mic", "aria-pressed") == "false" and s.page.is_hidden("#handsline")
    s.close()


def test_server_failure_at_runtime_carries_on_with_the_browser_without_another_tap(browser, broken_whisper_server):
    s = open_chat(browser, broken_whisper_server, stt_stub=True)
    p = s.page
    p.evaluate("window.__sttNext = {text: 'I have a sore throat', confidence: 0.9}")           # what the browser will hear after the fallback
    p.click("#mic")                                                                             # server mode: records audio, which fails
    p.wait_for_selector("#rec:not([hidden])")
    p.wait_for_timeout(2600)
    p.click("#mic")
    p.wait_for_selector("#toasts .toast--error", timeout=10000)
    assert "browser" in p.inner_text("#toasts").lower()
    s.shot("voice_2_server_failed")
    p.wait_for_selector(".msg--user", timeout=15000)                                            # hands-free: the browser took over by itself
    assert "sore throat" in p.locator(".msg--user .msg__text").last.inner_text()
    assert p.evaluate("window.__sttCalls.length") >= 1
    s.close()


def test_menu_lets_the_user_prefer_the_browser_engine(browser, server):
    s = open_chat(browser, server, stt_stub=True)
    p = s.page
    p.click("#menu-btn")
    assert p.is_visible("#stt-row")                                                             # both engines possible: offer the choice
    p.select_option("#stt-select", "browser")
    p.click("#menu-dlg [data-close]")
    speak(s, "I have a cough", 0.95)
    p.wait_for_selector(".msg--user")
    assert p.evaluate("window.__sttCalls.length") >= 1
    p.reload()                                                                                  # remembered
    p.wait_for_selector("#log .msg")
    p.click("#menu-btn")
    assert p.input_value("#stt-select") == "browser"
    s.close()


def test_no_engine_anywhere_falls_back_to_typing_with_a_clear_message(browser, no_whisper_server):
    s = open_chat(browser, no_whisper_server, stt_stub=False)
    s.page.add_init_script("window.SpeechRecognition = window.webkitSpeechRecognition = undefined;")
    s.page.reload()
    s.page.wait_for_selector("#log .msg")
    s.page.click("#mic")
    s.page.wait_for_selector("#toasts .toast--error")
    assert "type" in s.page.inner_text("#toasts").lower()
    assert s.page.evaluate("document.activeElement.id") == "msg"
    s.close()


def test_operator_can_make_the_browser_engine_the_default(browser, tmp_path):
    from tests.e2e.conftest import _serve
    url, srv = _serve(tmp_path, stt_default="browser")
    try:
        s = open_chat(browser, url, stt_stub=True)
        speak(s, "I have a cough", 0.95)
        s.page.wait_for_selector(".msg--user")
        assert s.page.evaluate("window.__sttCalls.length") >= 1                              # the browser engine, with no menu change needed
        s.page.click("#menu-btn")
        assert s.page.input_value("#stt-select") == "browser"
        s.close()
    finally:
        srv.shutdown()
