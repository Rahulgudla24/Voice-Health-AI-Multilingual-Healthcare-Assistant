"""JSON API (``/api``).  Every state-changing route is CSRF-protected and rate-limited by the hooks in ``app.py``.

Conventions
-----------
* errors: ``{"error": {"code", "message"}}`` -- the message is in the patient's language;
* ``reply.type``: ``question`` | ``assessment`` | ``emergency`` | ``clarify`` | ``confirm_transcript``;
* nothing medical is logged: only ids, counts and codes.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from flask import Blueprint, Response, g, jsonify, request, session

from app import dependency_report, error_response, overall_status, svc
from modules import asr as ASR
from modules import dialogue as DL
from modules import documents as DOC
from modules import guidance, i18n, security
from modules import language as L
from modules import risk as R
from modules.tts import TtsError

log = logging.getLogger(__name__)
bp = Blueprint("api", __name__, url_prefix="/api")
CONSENT_VERSION = 1
MAX_EDITS = 200


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def account_id() -> str | None:
    """Id of the signed-in user, or ``None`` (stale cookies for deleted accounts count as signed out)."""
    u = session.get("uid")
    if security.valid_id(u) and session.get("acct") and svc().storage.is_account(u):
        return u
    return None


def uid() -> str:
    """The current user's id.

    With ``REQUIRE_LOGIN`` it is always a registered account (otherwise :class:`security.AuthRequired` -> HTTP 401).  Without it,
    visitors who have not signed in get an anonymous, cookie-bound guest id.
    """
    s = svc()
    u = account_id()
    if u is None:
        if s.cfg.require_login:
            raise security.AuthRequired()
        u = session.get("uid")
        if not security.valid_id(u) or session.get("acct"):
            u = security.new_id()
            session.pop("acct", None)
            session["uid"] = u
            session.permanent = True
    s.storage.ensure_user(u)
    return u


PUBLIC_ENDPOINTS = frozenset({"api.bootstrap", "api.i18n_bundle", "api.health"})


@bp.before_request
def _require_login() -> None:
    """With REQUIRE_LOGIN every API route except bootstrap / i18n / health needs a signed-in account."""
    if svc().cfg.require_login and request.endpoint not in PUBLIC_ENDPOINTS and account_id() is None:
        raise security.AuthRequired()


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else ""


def public_user(user_id: str | None) -> dict[str, str] | None:
    acct = svc().storage.get_account(user_id) if user_id else None
    return {"name": acct["name"], "email": mask_email(acct["email"])} if acct else None


def body() -> dict[str, Any]:
    """JSON object or multipart form as a plain dict."""
    if request.mimetype == "multipart/form-data":
        return request.form.to_dict()
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def truthy(v: Any) -> bool:
    return v is True or str(v).strip().lower() in ("1", "true", "yes", "on")


def number(v: Any, lo: float, hi: float) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if lo <= x <= hi else None


def load(sid: Any) -> tuple[dict[str, Any], dict[str, Any]] | None:
    if not security.valid_id(sid):
        return None
    rec = svc().storage.load_session(sid, uid())
    if rec is None:
        return None
    g.lang = rec["state"]["language"]
    return rec, rec["state"]


def missing_session():
    return error_response("session_missing", 404)


def lang_info(state: dict[str, Any], turn: DL.Turn | None = None) -> dict[str, Any]:
    code = state["language"]
    meta = i18n.get_language(code).data["meta"]
    info = {"code": code, "name": meta["name"], "native": meta["native"], "tts": meta["tts"], "html_lang": meta["html_lang"],
            "romanized": state["romanized"], "locked": state["language_locked"], "changed": False, "confidence": 0.0, "source": "none"}
    if turn is not None:
        info.update(changed=turn.language_changed, confidence=round(turn.language_confidence, 2), source=turn.language_source)
    return info


def country_of(state: dict[str, Any]) -> str:
    return state.get("country") or svc().cfg.default_country


def status_notes(lang: str) -> list[str]:
    llm = svc().llm
    return [i18n.ui(lang, "status_llm_fallback")] if llm.enabled and not llm.available else []


def note_text(code: str, state: dict[str, Any]) -> str:
    lang = state["language"]
    if code == "language_switched":
        return i18n.template(lang, "language_switched", language=i18n.get_language(lang).data["meta"]["native"])
    return ""


def coords() -> tuple[float | None, float | None]:
    b = body()
    return number(b.get("lat"), -90, 90), number(b.get("lng"), -180, 180)


def summary_of(state: dict[str, Any]) -> dict[str, Any]:
    a = state.get("assessment") or {}
    return {"level": a.get("level"), "emergency": bool(a.get("emergency") or state["status"] == "emergency"),
            "symptoms": sorted(DL.present_symptoms(state)), "language": state["language"], "docs": sum(1 for f in state["findings"] if f.get("confirmed"))}


def persist(sid: str, state: dict[str, Any]) -> None:
    session["lang"] = state["language"]
    svc().storage.save_session(sid, uid(), state, language=state["language"], status=state["status"], summary=summary_of(state))


def sync_docs(sid: str, state: dict[str, Any]) -> None:
    s = svc()
    s.engine.sync_findings(state, s.docs.collect(sid, uid()))


def doc_public(d: dict[str, Any], lang: str) -> dict[str, Any]:
    payload = d["findings"] or {}
    out = {"id": d["id"], "filename": security.sanitize_filename(d["filename"]), "status": d["status"], "size": d["size"], "mime": d["mime"],
           "error": None, "warnings": [], "findings": [], "method": payload.get("method"), "pages": payload.get("pages"),
           "ocr_confidence": payload.get("ocr_confidence")}
    if d["status"] == "failed":
        out["error"] = {"code": d["error"] or "unreadable", "message": DOC.error_message(d["error"] or "unreadable", lang, svc().cfg.max_upload_mb)}
    if payload:
        out["warnings"] = [{"code": w, "message": DOC.warning_message(w, lang)} for w in payload.get("warnings", []) if DOC.warning_message(w, lang)]
        out["findings"] = DOC.public_findings(payload.get("findings", []), lang)
    return out


def result_for(state: dict[str, Any], assessment: R.Assessment) -> dict[str, Any]:
    lat, lng = coords()
    return guidance.build_result(state, assessment, state["language"], country_of(state), llm=svc().llm, lat=lat, lng=lng)


def finish_turn(sid: str, state: dict[str, Any], turn: DL.Turn) -> dict[str, Any]:
    """Alerts + result card + reply block for a finished dialogue turn."""
    s = svc()
    lang = state["language"]
    result = None
    if turn.assessment is not None:
        result = result_for(state, turn.assessment)
        if turn.assessment.emergency:
            lat, lng = coords()
            s.alerts.maybe_notify(sid, state, turn.assessment, country_of(state), (lat, lng) if lat is not None and lng is not None else None)
    q = turn.question
    if turn.kind in ("assessment", "emergency"):
        text = result["emergency"]["title"] if result and result.get("emergency") else (result["headline"] if result else "")
    elif turn.kind == "clarify":
        text = turn.message
    else:
        text = q["text"] if q else ""
    notes = [n for n in (note_text(c, state) for c in turn.notes) if n] + (result["notes"] if result else []) + status_notes(lang)
    return {"type": turn.kind, "text": text, "question": q, "facts": guidance.fact_rows(state, lang), "quick_replies": (q or {}).get("quick_replies", []), "message": turn.message,
            "result": result, "notes": notes, "turns": {"used": turn.turns_used, "max": turn.turns_max}}


def messages_for(sid: str) -> list[dict[str, Any]]:
    return svc().storage.list_messages(sid, uid())


# ---------------------------------------------------------------------------
# Bootstrap, i18n, consent, health
# ---------------------------------------------------------------------------
@bp.get("/bootstrap")
def bootstrap():
    s = svc()
    lang = i18n.normalize_language(request.args.get("lang") or session.get("lang") or "en")
    signed = account_id()
    if signed is None and session.get("acct"):                       # account was deleted elsewhere: drop the stale cookie state
        session.pop("acct", None)
        session.pop("uid", None)
    if signed is None and not s.cfg.require_login:
        uid()                                                          # guest mode: create the anonymous id as before
    consent = session.get("consent")
    asr_ok = s.asr.available()
    return jsonify({
        "csrf": security.issue_csrf_token(session),
        "auth": {"required": s.cfg.require_login, "user": public_user(signed)},
        "limits": {"max_upload_mb": s.cfg.max_upload_mb, "max_audio_seconds": s.cfg.max_audio_seconds, "min_audio_seconds": s.cfg.min_audio_seconds,
                   "max_text_chars": s.cfg.max_text_chars, "max_followup_turns": s.cfg.max_followup_turns, "retention_days": s.cfg.retention_days},
        "accept": [".pdf", ".doc", ".docx"],
        "languages": i18n.languages_public(), "countries": guidance.countries_public(), "default_country": s.cfg.default_country,
        "consent": consent, "consent_version": CONSENT_VERSION, "alerts_external": any(n.external for n in s.alerts.notifiers),
        "stt_default": s.cfg.stt_default,
        "features": {"voice": asr_ok, "llm": s.llm.available, "ocr": bool(DOC.tesseract_languages()), "tts": s.tts.available()},
        "lang": lang, "ui": i18n.ui_bundle(lang), "meta": i18n.get_language(lang).data["meta"], "disclaimer_short": i18n.template(lang, "disclaimer_short"),
        "emergency_default": guidance.country(s.cfg.default_country)["emergency"],
    })


@bp.get("/i18n/<code>")
def i18n_bundle(code: str):
    if not i18n.is_supported(code):
        return error_response("not_found", 404)
    meta = i18n.get_language(code).data["meta"]
    return jsonify({"lang": code, "meta": meta, "ui": i18n.ui_bundle(code),
                    "disclaimer": i18n.template(code, "disclaimer"), "disclaimer_short": i18n.template(code, "disclaimer_short")})


@bp.post("/consent")
def consent():
    b = body()
    if not truthy(b.get("accept")):
        return error_response("consent_required", 400, i18n.ui(g.lang, "consent_title"))
    session["consent"] = {"v": CONSENT_VERSION, "ts": int(time.time()), "alerts": truthy(b.get("alerts")), "location": truthy(b.get("location"))}
    uid()
    return jsonify({"consent": session["consent"]})


@bp.get("/health")
def health():
    s = svc()
    rep = dependency_report(s)
    status = overall_status(rep)
    return jsonify({"status": status, **rep}), (503 if status == "down" else 200)


@bp.post("/tts")
def speak():
    """Audio for one short passage in one of the supported languages (used only when the browser has no voice for it)."""
    s = svc()
    b = body()
    lang = i18n.normalize_language(b.get("lang") or session.get("lang") or "en")
    g.lang = lang
    try:
        audio = s.tts.synthesize(security.clean_text(b.get("text"), s.cfg.tts_max_chars), lang)
    except TtsError as exc:
        log.info("tts refused code=%s", exc.code)                       # never log the text: it can describe symptoms
        return error_response("tts_" + exc.code, 400 if exc.code in {"empty", "unsupported"} else 503)
    return Response(audio.data, mimetype=audio.mime, headers={"X-TTS-Engine": audio.engine})


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
@bp.post("/session")
def create_session():
    s = svc()
    consent_ = session.get("consent")
    if not consent_ or consent_.get("v") != CONSENT_VERSION:
        return error_response("consent_required", 403, i18n.ui(g.lang, "consent_title"))
    b = body()
    hint, ui_lang = b.get("language"), b.get("ui_language")
    if i18n.is_supported(hint):
        state = DL.new_state(hint, locked=True)                    # the patient explicitly chose the language
    else:
        state = DL.new_state(ui_lang if i18n.is_supported(ui_lang) else None, locked=False)   # UI language only seeds the greeting
    country = str(b.get("country") or "").upper()
    state["country"] = country if country in guidance.load_countries()["countries"] else s.cfg.default_country
    state["consent_alerts"], state["consent_location"] = bool(consent_.get("alerts")), bool(consent_.get("location"))
    q = s.engine.first_question(state)
    u = uid()
    sid = s.storage.create_session(u, state["language"], state)
    greeting = s.engine.greeting(state)
    s.storage.add_message(sid, "assistant", {"kind": "greeting", "text": greeting})
    persist(sid, state)
    return jsonify({"session_id": sid, "language": lang_info(state), "greeting": greeting, "question": q, "country": state["country"],
                    "notes": status_notes(state["language"])}), 201


@bp.get("/session/<sid>")
def get_session(sid: str):
    s = svc()
    rec = load(sid)
    if rec is None:
        return missing_session()
    _, state = rec
    lang = state["language"]
    docs = [doc_public(d, lang) for d in s.storage.list_documents(sid, uid())]
    result = None
    if state.get("assessment") and state["status"] in ("assessed", "emergency"):
        result = result_for(state, R.Assessment.from_dict(state["assessment"]))
    return jsonify({"id": sid, "status": state["status"], "language": lang_info(state), "messages": messages_for(sid),
                    "question": s.engine.current_question(state), "result": result, "documents": docs, "country": country_of(state),
                    "facts": guidance.fact_rows(state, lang), "turns": {"used": state["turns"], "max": s.engine.max_turns}})


@bp.delete("/session/<sid>")
def delete_session(sid: str):
    if not security.valid_id(sid) or not svc().storage.delete_session(sid, uid()):
        return missing_session()
    return jsonify({"deleted": True})


@bp.patch("/session/<sid>")
def patch_session(sid: str):
    """Change the language override (``"auto"`` clears it) and/or the country of this consultation."""
    s = svc()
    rec = load(sid)
    if rec is None:
        return missing_session()
    _, state = rec
    b = body()
    with s.locks.hold(sid):
        if "language" in b:
            s.engine.set_language(state, None if b["language"] in (None, "", "auto") else str(b["language"]))
        if str(b.get("country") or "").upper() in guidance.load_countries()["countries"]:
            state["country"] = str(b["country"]).upper()
        persist(sid, state)
    result = result_for(state, R.Assessment.from_dict(state["assessment"])) if state.get("assessment") and state["status"] != "collecting" else None
    return jsonify({"language": lang_info(state), "question": s.engine.current_question(state), "result": result, "country": country_of(state)})


@bp.post("/session/<sid>/assess")
def assess_now(sid: str):
    s = svc()
    rec = load(sid)
    if rec is None:
        return missing_session()
    _, state = rec
    with s.locks.hold(sid):
        sync_docs(sid, state)
        turn = s.engine.reassess(state)
        reply = finish_turn(sid, state, turn)
        s.storage.add_message(sid, "assistant", {"kind": turn.kind, "text": reply["text"], "question": reply["question"]})
        persist(sid, state)
    return jsonify({"reply": reply, "result": reply["result"], "language": lang_info(state, turn)})


# ---------------------------------------------------------------------------
# Chat
# ---------------------------------------------------------------------------
# The speech engine itself is broken or missing: tell the browser to use its own speech recognition.
ASR_SERVER_DOWN = frozenset({"engine_unavailable", "engine_failed", "ffmpeg_missing"})


def asr_error(exc: ASR.AsrError, lang: str):
    s = svc()
    key = {"too_short": "error_audio_short", "silent": "error_audio_silent", "too_long": "error_audio_long", "too_large": "error_too_large"
           }.get(exc.code, "error_audio_failed")
    if exc.code in ASR_SERVER_DOWN:
        return error_response("audio_" + exc.code, 503, i18n.ui(lang, "error_audio_unavailable"), fallback="browser")
    status = 413 if exc.code == "too_large" else 422
    return error_response("audio_" + exc.code, status, i18n.ui(lang, key, max_seconds=int(s.cfg.max_audio_seconds), max_mb=s.cfg.max_audio_mb))


@bp.post("/chat")
def chat():
    s = svc()
    b = body()
    sid = b.get("session_id")
    rec = load(sid)
    if rec is None:
        return missing_session()
    _, state = rec
    lang = state["language"]
    text = security.clean_text(b.get("text"), s.cfg.max_text_chars)
    choice = str(b.get("choice") or "")[:20] or None
    want_assessment = truthy(b.get("assess_now"))
    via = "text"
    transcript: dict[str, Any] | None = None
    detection = None

    audio = request.files.get("audio")
    with s.locks.hold(sid):
        if audio is not None:
            via = "voice"
            data = audio.read(s.cfg.max_audio_mb * 1024 * 1024 + 1)
            try:
                tr = s.asr.transcribe(data, state["language"] if state["language_detected"] else None, state["language_locked"])
            except ASR.AsrError as exc:
                log.info("audio rejected code=%s", exc.code)
                return asr_error(exc, lang)
            transcript = tr.to_public()
            text = security.clean_text(tr.text, s.cfg.max_text_chars)
            det = L.detect_text_language(text)
            if det.code is None and tr.language:
                det = L.Detection(tr.language, round(min(0.9, tr.language_probability * 0.9), 2), "asr", tr.romanized)
            detection = det
            if tr.needs_confirmation and not truthy(b.get("trusted")):
                shown = i18n.get_language(tr.language or lang)
                return jsonify({"transcript": text, "transcript_info": transcript, "needs_confirmation": True,
                                "language": {**lang_info(state), "code": tr.language or lang, "detected": tr.language},
                                "reply": {"type": "confirm_transcript", "text": i18n.template(tr.language or lang, "transcript_low"), "question": None,
                                          "quick_replies": [], "result": None, "notes": status_notes(lang), "message": ""},
                                "title": i18n.ui(tr.language or lang, "confirm_transcript_title"), "help": shown and i18n.ui(tr.language or lang, "confirm_transcript_help")})
        if not text and not choice and not want_assessment:
            return error_response("text_empty", 400)

        label = None
        if choice and state.get("pending"):
            label = next((r["label"] for r in s.engine.current_question(state)["quick_replies"] if r["choice"] == choice), None)
        sync_docs(sid, state)
        turn = s.engine.handle_message(state, text, detection=detection, choice=choice, assess_now=want_assessment)
        reply = finish_turn(sid, state, turn)
        user_msg = {"text": text or label or choice or "", "via": via if text else "choice"}
        if text or choice:
            s.storage.add_message(sid, "user", user_msg)
        s.storage.add_message(sid, "assistant", {"kind": turn.kind, "text": reply["text"], "question": reply["question"],
                                                 "message": reply["message"]})
        persist(sid, state)
    log.info("chat turn kind=%s via=%s lang=%s", turn.kind, via, state["language"])
    return jsonify({"transcript": text if via == "voice" else None, "transcript_info": transcript, "needs_confirmation": False,
                    "language": lang_info(state, turn), "reply": reply, "assessment": reply["result"]})


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------
@bp.post("/session/<sid>/documents")
def upload_document(sid: str):
    s = svc()
    rec = load(sid)
    if rec is None:
        return missing_session()
    _, state = rec
    lang = state["language"]
    f = request.files.get("file")
    if f is None or not f.filename:
        return error_response("bad_request", 400)
    data = f.read(s.cfg.max_upload_mb * 1024 * 1024 + 1)
    name = security.sanitize_filename(f.filename)
    if len(s.storage.list_documents(sid, uid())) >= 10:
        return error_response("too_many_files", 422, i18n.ui(lang, "error_too_large"))
    try:
        doc_id = s.docs.submit(sid, uid(), name, data, sex=state["facts"]["sex"], age=state["facts"]["age"], lang=lang)
    except DOC.DocumentError as exc:
        log.info("upload refused code=%s", exc.code)
        return error_response("file_" + exc.code, 413 if exc.code == "too_large" else 422, DOC.error_message(exc.code, lang, s.cfg.max_upload_mb))
    d = s.storage.get_document(doc_id, sid, uid())
    return jsonify({"document": doc_public(d, lang)}), 202


@bp.get("/session/<sid>/documents")
def list_documents(sid: str):
    s = svc()
    rec = load(sid)
    if rec is None:
        return missing_session()
    lang = rec[1]["language"]
    return jsonify({"documents": [doc_public(d, lang) for d in s.storage.list_documents(sid, uid())]})


def _after_document_change(sid: str, state: dict[str, Any]) -> dict[str, Any]:
    """Re-sync findings; if a result was already shown, recompute it so the patient sees the document's effect."""
    s = svc()
    sync_docs(sid, state)
    reply = None
    if state["status"] in ("assessed", "emergency"):
        turn = s.engine.reassess(state)
        reply = finish_turn(sid, state, turn)
    persist(sid, state)
    return {"reply": reply, "result": reply["result"] if reply else None}


@bp.patch("/session/<sid>/documents/<doc_id>/findings")
def review_findings(sid: str, doc_id: str):
    s = svc()
    rec = load(sid)
    if rec is None or not security.valid_id(doc_id):
        return missing_session()
    _, state = rec
    b = body()
    edits = b.get("edits") if isinstance(b.get("edits"), list) else []
    edits = [e for e in edits[:MAX_EDITS] if isinstance(e, dict)]
    with s.locks.hold(sid):
        d = s.storage.get_document(doc_id, sid, uid())
        if d is None or d["status"] != "done" or not d["findings"]:
            return error_response("not_found", 404)
        if truthy(b.get("confirm_all")):
            edits += [{"uid": f["uid"], "action": "confirm"} for f in d["findings"]["findings"] if not f.get("removed")]
        s.docs.review(sid, uid(), doc_id, edits, sex=state["facts"]["sex"])
        out = _after_document_change(sid, state)
    d = s.storage.get_document(doc_id, sid, uid())
    return jsonify({"document": doc_public(d, state["language"]), **out})


@bp.delete("/session/<sid>/documents/<doc_id>")
def delete_document(sid: str, doc_id: str):
    s = svc()
    rec = load(sid)
    if rec is None or not security.valid_id(doc_id):
        return missing_session()
    _, state = rec
    with s.locks.hold(sid):
        if not s.storage.delete_document(doc_id, sid, uid()):
            return error_response("not_found", 404)
        out = _after_document_change(sid, state)
    return jsonify({"deleted": True, **out})


# ---------------------------------------------------------------------------
# History and privacy
# ---------------------------------------------------------------------------
@bp.get("/history")
def history():
    lang = i18n.normalize_language(request.args.get("lang") or session.get("lang") or "en")
    rows = []
    for r in svc().storage.list_sessions(uid()):
        summ = r["summary"] or {}
        level = summ.get("level")
        rows.append({"id": r["id"], "updated_at": r["updated_at"], "created_at": r["created_at"], "status": r["status"], "language": r["language"],
                     "level": level, "level_label": i18n.template(lang, "level", level) if level in R.LEVELS else "",
                     "emergency": bool(summ.get("emergency")),
                     "symptoms": [i18n.symptom_display(lang, x) for x in summ.get("symptoms", [])], "documents": summ.get("docs", 0)})
    return jsonify({"sessions": rows})


@bp.delete("/me/data")
def delete_my_data():
    counts = svc().storage.delete_user_data(uid())
    session.clear()
    token = security.issue_csrf_token(session)
    log.info("user data deleted sessions=%d files=%d", counts["sessions"], counts["files"])
    return jsonify({"deleted": counts, "csrf": token})


# ---------------------------------------------------------------------------
# Compatibility wrappers (stateless) -- same shape family as the original prototype
# ---------------------------------------------------------------------------
def _stateless_analysis(text: str, language: str | None) -> dict[str, Any]:
    s = svc()
    state = DL.new_state(language, locked=bool(language and i18n.is_supported(language)))
    s.engine.first_question(state)
    turn = s.engine.handle_message(state, text, assess_now=True)
    lang = state["language"]
    out: dict[str, Any] = {"input_text": text, "language": lang, "language_name": i18n.get_language(lang).data["meta"]["name"],
                           "extraction": {"symptoms": sorted(DL.present_symptoms(state)), "severity": state["facts"]["severity"],
                                          "duration": state["facts"]["duration"]}}
    if turn.assessment is None:
        out.update(risk=None, guidance=None, message=turn.message)
        return out
    a = turn.assessment
    out["risk"] = {"level": a.level, "score": a.score, "reasoning": R.render_reasons(a, lang), "red_flags": [f.id for f in a.red_flags],
                   "confidence": a.confidence, "emergency": a.emergency}
    out["guidance"] = guidance.build_result(state, a, lang, s.cfg.default_country, llm=s.llm)
    return out


@bp.post("/analyze")
def analyze():
    b = body()
    text = security.clean_text(b.get("text"), svc().cfg.max_text_chars)
    if not text:
        return error_response("text_empty", 400)
    return jsonify(_stateless_analysis(text, b.get("language") if i18n.is_supported(b.get("language")) else None))


def _transcribe_upload() -> tuple[Any, Any]:
    s = svc()
    audio = request.files.get("audio")
    if audio is None:
        return None, error_response("bad_request", 400)
    hint = request.form.get("language")
    try:
        return s.asr.transcribe(audio.read(s.cfg.max_audio_mb * 1024 * 1024 + 1), hint if i18n.is_supported(hint) else None,
                                locked=False), None
    except ASR.AsrError as exc:
        return None, asr_error(exc, g.lang)


@bp.post("/transcribe")
def transcribe():
    tr, err = _transcribe_upload()
    if err is not None:
        return err
    return jsonify({"transcript": tr.text, "language": tr.language, **tr.to_public()})


@bp.post("/voice-query")
def voice_query():
    tr, err = _transcribe_upload()
    if err is not None:
        return err
    out = _stateless_analysis(tr.text, tr.language)
    out["transcript"] = tr.to_public()
    return jsonify(out)


# ---------------------------------------------------------------------------
# Test hook (only with the mock speech engine, which Config.validate refuses outside debug/testing)
# ---------------------------------------------------------------------------
@bp.post("/_test/transcript")
def queue_transcript():
    mock = svc().asr.mock
    if mock is None:
        return error_response("not_found", 404)
    b = body()
    mock.queue(str(b.get("text") or ""), str(b.get("language") or "en"), float(b.get("language_probability") or 0.95), float(b.get("quality") or 0.9))
    if isinstance(b.get("detect"), list):                           # scripted language identification: [["ta", 0.9], ["te", 0.05]]
        mock.queue_detection([(str(c), float(p)) for c, p in b["detect"] if isinstance(c, str)])
    return jsonify({"queued": True})
