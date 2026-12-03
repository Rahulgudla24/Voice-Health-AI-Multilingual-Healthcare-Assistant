"""Spoken input end to end through /api/chat: the engine's language identification drives the conversation language,
and every follow-up question afterwards comes back in that language."""
import io

import pytest

from tests.conftest import make_wav

TAMIL = "எனக்கு காய்ச்சல் மற்றும் தலைவலி இருக்கிறது"


def has(text, lo, hi):
    return any(lo <= ch <= hi for ch in text)


def speak(api, sid, **extra):
    wav = make_wav(3.0, lead=0.2, tail=0.2)
    r = api.multipart("/api/chat", {"session_id": sid, "audio": (io.BytesIO(wav), "speech.wav"), **extra})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


@pytest.fixture()
def api(tmp_path, cfg):
    """Language identification in its own pass is opt-in (ASR_LANGID); these tests exercise it."""
    from app import create_app
    from tests.conftest import ApiClient
    app = create_app(cfg.with_overrides({"asr_langid": True}))
    c = ApiClient(app)
    c.boot()
    yield c
    app.extensions["vh"].docs.shutdown()


@pytest.fixture()
def mock(api):
    return api.app.extensions["vh"].asr.mock


def test_tamil_speech_switches_the_conversation_and_the_follow_ups(api, mock):
    sid = api.start(ui_language="en")["session_id"]
    mock.queue_detection([("ta", 0.95), ("te", 0.03)])
    mock.queue(TAMIL, "ta", 0.95)
    out = speak(api, sid)
    assert out["language"]["code"] == "ta" and out["language"]["tts"] == "ta-IN"
    assert has(out["reply"]["question"]["text"], "஀", "௿")                           # the follow-up is in Tamil
    mock.queue("இல்லை", "ta", 0.95)
    out = speak(api, sid)
    assert has(out["reply"]["question"]["text"], "஀", "௿") and out["language"]["code"] == "ta"


def test_a_short_answer_does_not_flip_the_language_back(api, mock):
    sid = api.start(ui_language="en")["session_id"]
    mock.queue_detection([("ta", 0.95)])
    mock.queue(TAMIL, "ta", 0.95)
    speak(api, sid)
    mock.queue_detection([("en", 0.5), ("ta", 0.4), ("te", 0.1)])                                # "yes", 0.7 s: Whisper cannot tell
    mock.queue("ஆமாம்", "ta", 0.9)
    out = speak(api, sid)
    assert out["language"]["code"] == "ta"


def test_the_patient_can_change_language_mid_conversation(api, mock):
    sid = api.start(ui_language="en")["session_id"]
    mock.queue_detection([("ta", 0.95)])
    mock.queue(TAMIL, "ta", 0.95)
    speak(api, sid)
    mock.queue_detection([("hi", 0.97), ("ur", 0.02)])
    mock.queue("मुझे सीने में दर्द है", "hi", 0.95)
    out = speak(api, sid)
    assert out["language"]["code"] == "hi" and has(out["reply"]["question"]["text"] or out["reply"]["text"], "ऀ", "ॿ")


def test_a_manually_chosen_language_is_not_overridden_by_detection(api, mock):
    sid = api.start(ui_language="en")["session_id"]
    assert api.patch(f"/api/session/{sid}", {"language": "hi"}).status_code == 200
    mock.queue_detection([("ta", 0.99)])                                                         # ignored: the patient said Hindi
    mock.queue("मुझे बुखार है", "hi", 0.95)
    out = speak(api, sid)
    assert out["language"]["code"] == "hi" and out["language"]["locked"] is True
    assert mock.detect_calls == 0 and mock.calls[-1]["language"] == "hi"


def test_bootstrap_tells_the_page_which_engine_to_prefer(app):
    from tests.conftest import ApiClient
    assert ApiClient(app).get("/api/bootstrap").get_json()["stt_default"] == "auto"
