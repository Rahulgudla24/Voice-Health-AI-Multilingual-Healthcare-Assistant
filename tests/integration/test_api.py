"""HTTP API: sessions, chat per language, consent, CSRF, errors, history, privacy."""
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fixtures"))
import make_docs  # noqa: E402


def test_bootstrap_and_security_headers(app):
    r = app.test_client().get("/api/bootstrap")
    j = r.get_json()
    assert r.status_code == 200 and j["csrf"] and set(j["languages"]) == {"en", "ta", "te", "hi", "kn", "ml"} and j["default_country"] == "IN"
    assert "ta" in j["ui"].get("greeting", "ta") or j["ui"]["greeting"]
    h = r.headers
    assert "default-src 'self'" in h["Content-Security-Policy"] and h["X-Content-Type-Options"] == "nosniff"
    assert h["X-Frame-Options"] == "DENY" and h["Cache-Control"] == "no-store"
    cookie = r.headers.get("Set-Cookie", "")
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Secure" not in cookie


def test_cookie_secure_when_https_forced(cfg):
    from app import create_app
    c = create_app(cfg.with_overrides({"force_https": True})).test_client()
    r = c.get("/api/bootstrap")
    assert "Secure" in r.headers["Set-Cookie"] and "Strict-Transport-Security" in r.headers


def test_csrf_required_for_state_changes(app):
    c = app.test_client()
    c.get("/api/bootstrap")
    assert c.post("/api/consent", json={"accept": True}).status_code == 403
    assert c.post("/api/consent", json={"accept": True}, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert c.delete("/api/me/data").status_code == 403
    err = c.post("/api/chat", json={}).get_json()["error"]
    assert err["code"] == "csrf" and err["message"]


def test_consent_required_before_session(app):
    from tests.conftest import ApiClient
    a = ApiClient(app)
    a.boot(consent=False)
    r = a.post("/api/session", {})
    assert r.status_code == 403 and r.get_json()["error"]["code"] == "consent_required"
    assert a.post("/api/consent", {"accept": False}).status_code == 400


def test_session_and_text_flow_english(api):
    s = api.start()
    sid = s["session_id"]
    assert s["language"]["code"] == "en" and s["question"]["id"] == "core.symptoms" and s["greeting"]
    r = api.say(sid, "I have had a fever and a sore throat for two days")
    assert r["reply"]["type"] == "question" and r["reply"]["question"]["text"]
    seen = {r["reply"]["question"]["id"]}
    for _ in range(10):
        q = r["reply"]["question"]
        if r["reply"]["type"] != "question":
            break
        r = api.say(sid, "", choice="no" if q["type"] == "yesno" else "skip")
        if r["reply"]["type"] == "question":
            assert r["reply"]["question"]["id"] not in seen
            seen.add(r["reply"]["question"]["id"])
    assert r["reply"]["type"] == "assessment"
    res = r["assessment"]
    assert res["level"] in ("Low", "Medium") and res["disclaimer"] and res["next_steps"] and res["why"]
    got = api.get(f"/api/session/{sid}").get_json()
    assert got["status"] == "assessed" and got["result"]["level"] == res["level"] and len(got["messages"]) >= 4


LANG_CASES = [("ta", "எனக்கு இரண்டு நாட்களாக காய்ச்சலும் தலைவலியும் உள்ளது"), ("te", "నాకు రెండు రోజులుగా జ్వరం మరియు తలనొప్పి ఉంది"),
              ("hi", "मुझे दो दिनों से बुखार और सिरदर्द है"), ("kn", "ನನಗೆ ಎರಡು ದಿನಗಳಿಂದ ಜ್ವರ ಮತ್ತು ತಲೆನೋವು ಇದೆ"),
              ("ml", "എനിക്ക് രണ്ട് ദിവസമായി പനിയും തലവേദനയും ഉണ്ട്")]


@pytest.mark.parametrize("code,text", LANG_CASES)
def test_language_detected_and_replies_in_script(api, code, text):
    from modules import language as L
    sid = api.start()["session_id"]
    r = api.say(sid, text)
    assert r["language"]["code"] == code
    assert L.in_script(r["reply"]["text"], code, min_ratio=0.5)
    for _ in range(10):
        if r["reply"]["type"] != "question":
            break
        r = api.say(sid, "", choice="no" if r["reply"]["question"]["type"] == "yesno" else "skip")
    res = r["assessment"]
    assert res and L.in_script(res["disclaimer"], code, min_ratio=0.5) and L.in_script(res["headline"], code, min_ratio=0.5)
    assert all(L.in_script(x, code, min_ratio=0.3) for x in res["next_steps"])


def test_language_switches_mid_conversation(api):
    sid = api.start()["session_id"]
    assert api.say(sid, "I have a headache")["language"]["code"] == "en"
    r = api.say(sid, "எனக்கு இரண்டு நாட்களாக காய்ச்சல் உள்ளது")
    assert r["language"]["code"] == "ta" and r["language"]["changed"] and r["reply"]["notes"]
    assert api.say(sid, "yes")["language"]["code"] == "ta"          # a short English reply does not flip it back


def test_manual_language_override(api):
    sid = api.start()["session_id"]
    r = api.patch(f"/api/session/{sid}", {"language": "hi"}).get_json()
    assert r["language"]["code"] == "hi" and r["language"]["locked"] and r["question"]["text"]
    assert api.say(sid, "I have a cough")["language"]["code"] == "hi"      # locked
    r = api.patch(f"/api/session/{sid}", {"language": "auto"}).get_json()
    assert not r["language"]["locked"]


def test_emergency_banner_and_single_alert(api, caplog):
    import logging
    sid = api.start()["session_id"]
    with caplog.at_level(logging.WARNING):
        r = api.say(sid, "I have severe chest pain and I cannot breathe")
        r2 = api.post("/api/session/%s/assess" % sid, {}).get_json()
    assert r["reply"]["type"] == "emergency" and r["assessment"]["level"] == "High"
    em = r["assessment"]["emergency"]
    assert em["call"]["tel"].startswith("tel:") and "maps" in em["hospital"]["url"] and em["speak"]
    assert caplog.text.count("EMERGENCY ALERT") == 1                      # only once per session
    assert "chest" not in caplog.text.lower()                              # no PHI in the alert log


def test_empty_message_and_unknown_session(api):
    sid = api.start()["session_id"]
    assert api.post("/api/chat", {"session_id": sid, "text": "   "}).get_json()["error"]["code"] == "text_empty"
    assert api.post("/api/chat", {"session_id": "x" * 20, "text": "hi"}).status_code == 404
    assert api.get("/api/session/not-a-real-id-123456").status_code == 404


def test_other_users_cannot_read_a_session(app, api):
    from tests.conftest import ApiClient
    sid = api.start()["session_id"]
    other = ApiClient(app)
    other.boot()
    assert other.get(f"/api/session/{sid}").status_code == 404
    assert other.post("/api/chat", {"session_id": sid, "text": "hi"}).status_code == 404
    assert other.delete(f"/api/session/{sid}").status_code == 404


def test_mock_voice_flow_with_confirmation(api):
    sid = api.start()["session_id"]
    from tests.conftest import make_wav
    wav = make_wav(2.0)
    api.post("/api/_test/transcript", {"text": "मुझे दो दिनों से बुखार है", "language": "hi", "quality": 0.9})
    r = api.multipart("/api/chat", {"session_id": sid, "audio": (io.BytesIO(wav), "a.wav")}).get_json()
    assert r["transcript"] and r["language"]["code"] == "hi" and r["reply"]["type"] == "question"
    api.post("/api/_test/transcript", {"text": "uh fev", "language": "en", "quality": 0.2})
    r = api.multipart("/api/chat", {"session_id": sid, "audio": (io.BytesIO(wav), "b.wav")}).get_json()
    assert r["needs_confirmation"] and r["reply"]["type"] == "confirm_transcript" and r["transcript"]


def test_bad_audio_is_a_friendly_error(api):
    from tests.conftest import make_wav
    sid = api.start()["session_id"]
    r = api.multipart("/api/chat", {"session_id": sid, "audio": (io.BytesIO(make_wav(0.1)), "a.wav")})
    assert r.status_code == 422 and r.get_json()["error"]["message"]
    r = api.multipart("/api/chat", {"session_id": sid, "audio": (io.BytesIO(b"not audio at all"), "a.wav")})
    assert r.status_code == 422


def test_rate_limit(app, cfg):
    from app import create_app
    from tests.conftest import ApiClient
    a = ApiClient(create_app(cfg.with_overrides({"rate_limit_chat": "3/minute"})))
    a.boot()
    sid = a.start()["session_id"]
    codes = [a.post("/api/chat", {"session_id": sid, "text": "cough"}).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3] == 429
    r = a.post("/api/chat", {"session_id": sid, "text": "cough"})
    assert r.headers["Retry-After"] and r.get_json()["error"]["code"] == "rate_limit"


def test_oversize_request_rejected(api):
    r = api.multipart("/api/session/%s/documents" % api.start()["session_id"], {"file": (io.BytesIO(b"0" * (12 * 1024 * 1024)), "x.pdf")})
    assert r.status_code == 413 and r.get_json()["error"]["code"] == "file_too_large" and "10" in r.get_json()["error"]["message"]
    r = api.multipart("/api/session/%s/documents" % api.start()["session_id"], {"file": (io.BytesIO(b"0" * (30 * 1024 * 1024)), "x.pdf")})
    assert r.status_code == 413 and r.get_json()["error"]["code"] == "too_large"        # whole request over the hard limit


def test_health_endpoint(api):
    j = api.get("/api/health").get_json()
    assert j["status"] in ("ok", "degraded") and j["database"] is True and "asr" in j and "llm" in j and "ocr" in j
    assert j["languages"]["complete"] is True
    assert "key" not in json.dumps(j).lower().replace("keys", "")


def test_history_and_delete_session(api):
    sid = api.start()["session_id"]
    api.say(sid, "I have a bad cough")
    h = api.get("/api/history").get_json()["sessions"]
    assert len(h) == 1 and h[0]["id"] == sid and "cough" in " ".join(h[0]["symptoms"]).lower()
    assert api.delete(f"/api/session/{sid}").get_json()["deleted"]
    assert api.get("/api/history").get_json()["sessions"] == []


def test_delete_my_data(api, app):
    sids = [api.start()["session_id"] for _ in range(2)]
    api.say(sids[0], "fever")
    r = api.delete("/api/me/data").get_json()
    assert r["deleted"]["sessions"] == 2 and r["csrf"]
    api.csrf = r["csrf"]
    assert api.get("/api/history").get_json()["sessions"] == []
    assert api.get(f"/api/session/{sids[0]}").status_code == 404


def test_stateless_analyze_compat(api):
    r = api.post("/api/analyze", {"text": "மார்பு வலி உள்ளது", "language": "ta"}).get_json()
    assert r["language"] == "ta" and r["risk"]["level"] in ("Medium", "High") and "chest pain" in r["extraction"]["symptoms"]
    assert api.post("/api/analyze", {"text": ""}).status_code == 400


# ---------------------------------------------------------------- documents over HTTP
def upload(api, sid, name, data):
    return api.multipart(f"/api/session/{sid}/documents", {"file": (io.BytesIO(data), name)})


def test_upload_review_and_effect_on_result(api):
    sid = api.start()["session_id"]
    api.say(sid, "I feel very tired and weak")
    r = api.post(f"/api/session/{sid}/assess", {}).get_json()
    before = r["result"]["level"]
    pdf = make_docs.make_pdf(make_docs.report_lines(labs=[("Potassium", "6.9", "mmol/L", "3.5 - 5.1", "H")]))
    up = upload(api, sid, "labs.pdf", pdf)
    assert up.status_code == 202
    doc = up.get_json()["document"]
    assert doc["status"] == "done" and any(f["id"] == "potassium" and f["flag"] == "critical_high" and f["flag_label"] for f in doc["findings"])
    assert all(not f["confirmed"] for f in doc["findings"])
    same = api.post(f"/api/session/{sid}/assess", {}).get_json()["result"]["level"]
    assert same == before                                                  # unconfirmed findings change nothing
    patched = api.patch(f"/api/session/{sid}/documents/{doc['id']}/findings", {"confirm_all": True}).get_json()
    assert patched["result"]["level"] == "High" and patched["result"]["emergency"]
    assert any(f["name"] for f in patched["result"]["findings"])
    uid_ = next(f["uid"] for f in patched["document"]["findings"] if f["id"] == "potassium")
    again = api.patch(f"/api/session/{sid}/documents/{doc['id']}/findings", {"edits": [{"uid": uid_, "action": "remove"}]}).get_json()
    assert again["result"]["level"] != "High"
    gone = api.delete(f"/api/session/{sid}/documents/{doc['id']}").get_json()
    assert gone["deleted"] and api.get(f"/api/session/{sid}/documents").get_json()["documents"] == []


@pytest.mark.parametrize("name,code", [("fake.pdf", "file_type_mismatch"), ("notes.txt", "file_unsupported_type"), ("macro.docx", "file_unsafe"),
                                       ("empty.pdf", "file_empty")])
def test_upload_refusals_are_localised(api, name, code):
    docs = make_docs.build_all()
    sid = api.start(language="ta")["session_id"]
    r = upload(api, sid, name, docs[name])
    assert r.status_code == 422 and r.get_json()["error"]["code"] == code
    from modules import language as L
    assert L.in_script(r.get_json()["error"]["message"], "ta", min_ratio=0.3)
    assert api.get(f"/api/session/{sid}/documents").get_json()["documents"] == []


def test_failed_extraction_reported_without_breaking_session(api):
    from PIL import Image
    from modules import documents as D
    if not D.tesseract_languages():
        pytest.skip("Tesseract not installed")
    buf = io.BytesIO()
    Image.new("RGB", (600, 400), "white").save(buf, "PNG")
    sid = api.start()["session_id"]
    d = upload(api, sid, "blank.png", buf.getvalue()).get_json()["document"]
    assert d["status"] == "failed" and d["error"]["code"] == "no_text" and d["error"]["message"]
    assert api.say(sid, "I have a cough")["reply"]["type"] == "question"


def test_documents_isolated_per_user(app, api):
    from tests.conftest import ApiClient
    sid = api.start()["session_id"]
    d = upload(api, sid, "r.pdf", make_docs.make_pdf(make_docs.report_lines())).get_json()["document"]
    other = ApiClient(app)
    other.boot()
    assert other.get(f"/api/session/{sid}/documents").status_code == 404
    assert other.patch(f"/api/session/{sid}/documents/{d['id']}/findings", {"confirm_all": True}).status_code == 404


def test_uploaded_file_stored_encrypted_and_removed_with_session(api, app):
    sid = api.start()["session_id"]
    upload(api, sid, "r.pdf", make_docs.make_pdf(make_docs.report_lines()))
    files = list(Path(app.extensions["vh"].storage.upload_dir).glob("*"))
    assert len(files) == 1 and b"Hemoglobin" not in files[0].read_bytes() and files[0].suffix == ".enc"
    api.delete(f"/api/session/{sid}")
    assert list(Path(app.extensions["vh"].storage.upload_dir).glob("*")) == []


def test_database_holds_no_plaintext(api, app):
    sid = api.start()["session_id"]
    api.say(sid, "I have a very rare symptom: zebra cough and fever")
    upload(api, sid, "r.pdf", make_docs.make_pdf(make_docs.report_lines()))
    db = Path(app.extensions["vh"].cfg.database_path)
    raw = b"".join(p.read_bytes() for p in db.parent.glob(db.name + "*"))
    for needle in (b"zebra", b"Penicillin", b"Metformin", b"labs.pdf", b"r.pdf", b"fever"):
        assert needle not in raw


# ---- voice failures: each cause gets its own, truthful answer ------------------------------------------------------
def _audio(api, sid, wav):
    return api.multipart("/api/chat", {"session_id": sid, "audio": (io.BytesIO(wav), "a.wav")})


def test_missing_speech_engine_tells_the_browser_to_use_its_own_recognition(cfg):
    from app import create_app
    from tests.conftest import ApiClient, make_wav
    app = create_app(cfg.with_overrides({"asr_engine": "whisper"}))             # faster-whisper is not installed in the test environment
    a = ApiClient(app)
    boot = a.boot()
    assert boot["features"]["voice"] is False
    sid = a.start()["session_id"]
    r = _audio(a, sid, make_wav(2.0))
    err = r.get_json()["error"]
    assert r.status_code == 503 and err["code"] == "audio_engine_unavailable" and err["fallback"] == "browser"
    assert "browser" in err["message"].lower() and "could not understand" not in err["message"].lower()


def test_missing_ffmpeg_is_reported_the_same_way(api, monkeypatch):
    from modules import asr
    from tests.conftest import make_wav
    monkeypatch.setattr(asr, "ffmpeg_path", lambda: None)
    sid = api.start()["session_id"]
    r = _audio(api, sid, make_wav(2.0))
    assert r.status_code == 503 and r.get_json()["error"]["code"] == "audio_ffmpeg_missing" and r.get_json()["error"]["fallback"] == "browser"


def test_silence_says_nothing_was_heard_not_that_it_was_too_short(api):
    from tests.conftest import make_wav
    sid = api.start()["session_id"]
    r = _audio(api, sid, make_wav(2.0, kind="silence"))
    err = r.get_json()["error"]
    assert r.status_code == 422 and err["code"] == "audio_silent" and "hear" in err["message"] and "too short" not in err["message"]


def test_voice_error_messages_exist_in_every_language(api):
    from modules import i18n
    for code in i18n.supported_codes():
        for key in ("error_audio_unavailable", "error_audio_silent", "stt_notice", "stt_nothing", "stt_unsupported", "stt_network"):
            assert i18n.ui(code, key).strip(), (code, key)
