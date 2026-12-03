"""Hands-free voice conversation, automatic language switching, and spoken replies in Tamil / Hindi (real Chromium).

The "patient" is scripted: a tone that switches on when the app opens the microphone (MIC_STUB).  The speech engine is the mock
Whisper, whose transcripts the test queues; the browser's speech synthesis is the recording stub (TTS_STUB)."""
import pytest

from tests.e2e.conftest import Session

pytestmark = pytest.mark.e2e
FAST_VAD = "window.__vhVad = {silenceMs: 600, noSpeechMs: 4000}"


def open_chat(browser, base, **kw):
    kw.setdefault("mic_stub", True)
    s = Session(browser, base, "mobile", **kw)
    s.open()
    s.page.evaluate(FAST_VAD)
    return s


def mock_asr(srv):
    """The scripted speech engine, emptied: the server is shared by several tests."""
    m = srv.app.extensions["vh"].asr.mock
    m._queue.clear(); m.detections.clear(); m.calls.clear(); m.detect_calls = 0
    return m


def spoken(p):
    return [x for x in p.evaluate("window.__spoken") if x["text"]]


def has_tamil(text):
    return any("஀" <= ch <= "௿" for ch in text)


def test_one_tap_runs_the_whole_conversation_and_stops_at_the_assessment(browser, server):
    s = open_chat(browser, server)
    p = s.page
    m = mock_asr(server)
    m.queue("I have a fever and a headache", "en", 0.95)
    for _ in range(14):
        m.queue("no", "en", 0.95)
    p.evaluate("window.__mic.auto = true")
    p.click("#mic")                                                       # the only tap of the whole consultation
    p.wait_for_selector("#handsline:not([hidden])")
    p.wait_for_selector(".sheet", timeout=90000)
    users = p.locator(".msg--user .msg__text").all_inner_texts()
    assert users[0] == "I have a fever and a headache" and len(users) >= 3                        # several answers, no more taps
    assert p.evaluate("window.__mic.starts") >= 3                                                  # the microphone re-opened by itself
    p.wait_for_function("document.querySelector('#handsline').hidden", timeout=5000)
    assert p.get_attribute("#mic", "aria-pressed") == "false"
    assert "Voice conversation finished" in p.inner_text("#log")
    starts = p.evaluate("window.__mic.starts")
    p.wait_for_timeout(2500)
    assert p.evaluate("window.__mic.starts") == starts                                             # after the assessment it stays off
    said = spoken(p)
    assert any("not a medical diagnosis" in x["text"].lower() or "preliminary" in x["text"].lower() for x in said[-3:])   # the assessment is read aloud
    assert not s.errors, s.errors
    s.shot("handsfree_done")
    s.close()


def test_the_microphone_is_never_open_while_the_app_is_speaking(browser, server):
    s = open_chat(browser, server)
    p = s.page
    p.evaluate("""() => {                                                  // each utterance takes 1.2 s; log whether the mic was open meanwhile
        window.__overlap = false;
        const synth = window.speechSynthesis, speak = synth.speak.bind(synth);
        synth.speak = (u) => { window.__speakingNow = true; if (document.querySelector('#mic').getAttribute('aria-pressed') === 'true') window.__overlap = true;
          speak(u); setTimeout(() => { window.__speakingNow = false; }, 1200); };
    }""")
    m = mock_asr(server)
    m.queue("I have a cough", "en", 0.95)
    p.evaluate("window.__mic.auto = true")
    p.click("#mic")
    p.wait_for_function("window.__mic.starts >= 2", timeout=60000)
    assert p.evaluate("window.__overlap") is False
    s.close()


def test_spoken_tamil_switches_screen_and_voice_before_the_first_reply_is_spoken(browser, server):
    """Regression: the first reply after an automatic switch used to be spoken with the OLD language's voice."""
    s = open_chat(browser, server)
    p = s.page
    m = mock_asr(server)
    m.queue("எனக்கு காய்ச்சல் மற்றும் தலைவலி இருக்கிறது", "ta", 0.95)
    p.evaluate("window.__mic.auto = true")
    p.click("#mic")
    p.wait_for_function("document.documentElement.lang === 'ta'", timeout=30000)
    p.wait_for_function("window.__spoken.some(x => x.text)", timeout=15000)
    first = spoken(p)[0]
    assert first["lang"] == "ta-IN" and has_tamil(first["text"]), first                           # Tamil question, Tamil voice
    assert has_tamil(p.locator(".msg--assistant .msg__text").last.inner_text())                   # and shown in Tamil too
    s.close()


def test_follow_up_questions_stay_in_the_patients_language(browser, server):
    s = open_chat(browser, server)
    p = s.page
    m = mock_asr(server)
    m.queue("எனக்கு காய்ச்சல் மற்றும் தலைவலி இருக்கிறது", "ta", 0.95)
    for _ in range(4):
        m.queue("இல்லை", "ta", 0.95)
    p.evaluate("window.__mic.auto = true")
    p.click("#mic")
    p.wait_for_function("document.querySelectorAll('.msg--user').length >= 3", timeout=60000)
    questions = p.locator(".msg--assistant .msg__text").all_inner_texts()[1:]
    assert len(questions) >= 2 and all(has_tamil(q) for q in questions), questions
    assert all(x["lang"] == "ta-IN" for x in spoken(p))
    s.close()


def test_hindi_is_spoken_with_the_hindi_voice(browser, server):
    s = open_chat(browser, server)
    p = s.page
    m = mock_asr(server)
    m.queue("मुझे दो दिन से बुखार और खांसी है", "hi", 0.95)
    p.evaluate("window.__mic.auto = true")
    p.click("#mic")
    p.wait_for_function("document.documentElement.lang === 'hi'", timeout=30000)
    p.wait_for_function("window.__spoken.some(x => x.text)", timeout=15000)
    assert spoken(p)[0]["lang"] == "hi-IN"
    s.close()


def test_tap_pauses_and_escape_pauses(browser, server):
    s = open_chat(browser, server)
    p = s.page
    p.click("#mic")
    p.wait_for_selector("#handsline[data-state=listening]")
    assert p.get_attribute("#mic", "aria-pressed") == "true"
    p.keyboard.press("Escape")
    p.wait_for_function("document.querySelector('#handsline').hidden")
    assert p.get_attribute("#mic", "aria-pressed") == "false" and "paused" in p.inner_text("#log").lower()
    p.click("#mic")                                                       # starts again
    p.wait_for_selector("#handsline[data-state=listening]")
    p.click("#rec-cancel")
    p.wait_for_function("document.querySelector('#handsline').hidden")
    assert p.get_attribute("#mic", "aria-pressed") == "false"
    s.close()


def test_typing_leaves_the_voice_conversation(browser, server):
    s = open_chat(browser, server)
    p = s.page
    p.click("#mic")
    p.wait_for_selector("#handsline[data-state=listening]")
    p.fill("#msg", "I have a sore throat")
    p.press("#msg", "Enter")
    p.wait_for_selector(".msg--user")
    p.wait_for_function("document.querySelector('#handsline').hidden")
    assert p.get_attribute("#mic", "aria-pressed") == "false"
    p.wait_for_timeout(1500)
    assert p.evaluate("window.__mic.starts") == 1                                                  # it did not reopen
    s.close()


def test_silence_ends_hands_free_after_two_tries(browser, server):
    s = open_chat(browser, server)
    p = s.page
    p.evaluate("window.__vhVad = {silenceMs: 600, noSpeechMs: 1200}")
    p.click("#mic")                                                       # nobody speaks
    p.wait_for_function("document.querySelector('#log').innerText.includes('stopped listening')", timeout=20000)
    assert p.evaluate("window.__mic.starts") == 2 and p.get_attribute("#mic", "aria-pressed") == "false"
    s.close()


def test_setting_off_restores_tap_to_start_tap_to_stop(browser, server):
    s = open_chat(browser, server)
    p = s.page
    p.click("#menu-btn")
    p.uncheck("#hands-toggle")
    p.click("#menu-dlg [data-close]")
    p.click("#mic")
    p.wait_for_selector("#rec:not([hidden])")
    assert p.is_hidden("#handsline")
    p.wait_for_timeout(6000)                                              # no automatic end without the setting
    assert p.get_attribute("#mic", "aria-pressed") == "true"
    p.click("#mic")
    p.wait_for_selector("#rec", state="hidden")
    p.reload()
    p.wait_for_selector("#log .msg")
    p.click("#menu-btn")
    assert p.is_checked("#hands-toggle") is False                                                 # remembered
    s.close()


def test_server_voice_speaks_tamil_when_the_device_has_no_tamil_voice(browser, tts_server):
    s = Session(browser, tts_server, "mobile", voice_langs=["en"])
    s.open()
    p = s.page
    p.evaluate("window.__sttNext = null")
    s.send("எனக்கு காய்ச்சல் இருக்கிறது")
    p.wait_for_function("document.documentElement.lang === 'ta'", timeout=15000)
    assert "online voice" in p.inner_text("#log").lower() or "இணையக் குரல்" in p.inner_text("#log")           # the privacy note, in the patient's language
    p.wait_for_selector(".msg--assistant .msg__tools button")                                      # the Read aloud button exists thanks to the server voice
    p.locator(".msg--assistant .msg__tools button").last.click()
    p.wait_for_function("window.__played.some(x => x.blob)", timeout=15000)
    calls = tts_server.app.extensions["vh"].tts.engine.calls
    assert calls and calls[-1][1] == "ta" and has_tamil(calls[-1][0])
    assert not [x for x in spoken(p) if has_tamil(x["text"])]                                      # no English voice mumbling Tamil
    assert not s.errors, s.errors
    s.close()


def test_online_voice_can_be_switched_off(browser, tts_server):
    s = Session(browser, tts_server, "mobile", voice_langs=["en"])
    s.open()
    p = s.page
    p.click("#menu-btn")
    assert p.is_visible("#online-row")
    p.uncheck("#online-toggle")
    p.click("#menu-dlg [data-close]")
    s.send("எனக்கு காய்ச்சல் இருக்கிறது")
    p.wait_for_function("document.documentElement.lang === 'ta'", timeout=15000)
    p.wait_for_timeout(500)
    assert p.locator(".msg--assistant").last.locator(".msg__tools").count() == 0                   # text only, as the patient chose
    assert tts_server.app.extensions["vh"].tts.engine.calls == []
    s.close()


def test_without_a_server_voice_the_menu_hides_the_online_option(browser, server):
    s = Session(browser, server, "mobile")
    s.open()
    s.page.click("#menu-btn")
    assert s.page.is_hidden("#online-row")
    s.close()
