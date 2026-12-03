"""POST /api/tts: auth, CSRF, validation, limits, and what the bootstrap advertises."""
import pytest


@pytest.fixture()
def tts_api(tmp_path, cfg):
    from app import create_app
    from tests.conftest import ApiClient
    app = create_app(cfg.with_overrides({"tts_engine": "mock"}))
    c = ApiClient(app)
    c.boot()
    yield c
    app.extensions["vh"].docs.shutdown()


def test_bootstrap_and_health_report_the_voice(tts_api, api):
    assert tts_api.get("/api/bootstrap").get_json()["features"]["tts"] is True
    assert tts_api.get("/api/health").get_json()["tts"]["engine"] == "mock"
    assert api.get("/api/bootstrap").get_json()["features"]["tts"] in (False, True)       # depends on installed packages, never an error


def test_speaks_in_each_language(tts_api):
    for code, text in (("ta", "காய்ச்சல் இருக்கிறதா?"), ("te", "జ్వరం ఉందా?"), ("hi", "क्या आपको बुखार है?")):
        r = tts_api.post("/api/tts", {"text": text, "lang": code})
        assert r.status_code == 200 and r.mimetype == "audio/wav" and r.data[:4] == b"RIFF", code
    assert [c[1] for c in tts_api.app.extensions["vh"].tts.engine.calls] == ["ta", "te", "hi"]


def test_csrf_is_required(tts_api):
    r = tts_api.http.post("/api/tts", json={"text": "hello", "lang": "en"})
    assert r.status_code == 403


def test_bad_input(tts_api):
    assert tts_api.post("/api/tts", {"text": "", "lang": "en"}).status_code == 400
    assert tts_api.post("/api/tts", {"text": "***", "lang": "en"}).status_code == 400
    assert tts_api.post("/api/tts", {"lang": "en"}).status_code == 400
    r = tts_api.post("/api/tts", {"text": "x" * 5000, "lang": "en"})
    assert r.status_code == 200 and len(tts_api.app.extensions["vh"].tts.engine.calls[-1][0]) <= 600


def test_unknown_language_falls_back_to_english(tts_api):
    assert tts_api.post("/api/tts", {"text": "hello", "lang": "xx"}).status_code == 200
    assert tts_api.app.extensions["vh"].tts.engine.calls[-1][1] == "en"


def test_unavailable_is_503_with_a_localised_message(api):
    api.app.extensions["vh"].tts.engine = None
    r = api.post("/api/tts", {"text": "hello", "lang": "ta"})
    assert r.status_code == 503 and r.get_json()["error"]["code"] == "tts_unavailable"


def test_engine_failure_is_503_and_the_text_is_not_logged(tts_api, caplog):
    tts_api.app.extensions["vh"].tts.engine.fail = True
    with caplog.at_level("DEBUG"):
        r = tts_api.post("/api/tts", {"text": "chest pain for two days", "lang": "en"})
    assert r.status_code == 503 and r.get_json()["error"]["code"] == "tts_failed"
    assert "chest pain" not in caplog.text


def test_rate_limited(tmp_path, cfg):
    from app import create_app
    from tests.conftest import ApiClient
    app = create_app(cfg.with_overrides({"tts_engine": "mock", "rate_limit_tts": "3/minute"}))
    c = ApiClient(app)
    c.boot()
    codes = [c.post("/api/tts", {"text": f"sentence {i}", "lang": "en"}).status_code for i in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    app.extensions["vh"].docs.shutdown()


def test_login_is_required_when_the_app_requires_it(login_app):
    from tests.conftest import ApiClient
    c = ApiClient(login_app)
    c.boot(consent=False)
    assert c.post("/api/tts", {"text": "hello", "lang": "en"}).status_code == 401
