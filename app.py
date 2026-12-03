"""Nivaran AI -- Flask application factory.

Run (development):   python app.py            (set APP_DEBUG=1; keys are generated for you)
Run (production):    gunicorn -w 2 --threads 4 "app:create_app()"        (Windows: ``waitress-serve --call app:create_app``)
Housekeeping:        flask --app app purge | check-languages | check

All behaviour lives in ``modules/``; this file only wires configuration, security hooks, services and blueprints.
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import click
from flask import Flask, Response, g, jsonify, request, session
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from config import BASE_DIR, Config, ConfigError
from modules import alerts, asr, dialogue, documents, i18n, security
from modules import tts as tts_mod
from modules.llm import LlmClient
from modules.storage import Storage

log = logging.getLogger("app")
NOISY_LOGGERS = ("pdfminer", "PIL", "urllib3", "faster_whisper", "multipart", "werkzeug", "matplotlib")


@dataclass
class Services:
    """Everything the request handlers share (one instance per app)."""

    cfg: Config
    crypto: security.Crypto
    storage: Storage
    llm: LlmClient
    asr: asr.AsrService
    engine: dialogue.DialogueEngine
    docs: documents.DocumentService
    alerts: alerts.AlertService
    limiter: security.RateLimiter
    locks: dialogue.SessionLocks
    throttle: security.LoginThrottle
    tts: tts_mod.TtsService


def build_services(cfg: Config) -> Services:
    crypto = security.Crypto(cfg.encryption_key)
    storage = Storage(cfg.database_path, cfg.upload_dir, crypto, cfg.retention_days, database_url=cfg.database_url, supabase_url=cfg.supabase_url, supabase_key=cfg.supabase_service_role_key, storage_bucket=cfg.supabase_storage_bucket)
    storage.init_db()
    llm = LlmClient(cfg)
    return Services(cfg=cfg, crypto=crypto, storage=storage, llm=llm, asr=asr.AsrService(cfg, llm), engine=dialogue.DialogueEngine(cfg, llm),
                    docs=documents.DocumentService(cfg, storage, llm), alerts=alerts.AlertService(cfg), limiter=security.RateLimiter(),
                    locks=dialogue.SessionLocks(), throttle=security.LoginThrottle(), tts=tts_mod.TtsService(cfg))


def svc() -> Services:
    from flask import current_app
    return current_app.extensions["vh"]


def _bucket(path: str, method: str) -> str:
    if method == "POST" and path in ("/api/chat", "/api/transcribe", "/api/analyze", "/api/voice-query"):
        return "chat"
    if method in ("POST", "PATCH") and "/documents" in path:
        return "upload"
    if method == "POST" and path.startswith("/api/auth/"):
        return "auth"
    if method == "POST" and path == "/api/tts":
        return "tts"
    return "default"


def create_app(config: Config | dict[str, Any] | None = None) -> Flask:
    """Build the application.  ``config`` may be a :class:`Config`, a dict of overrides, or ``None`` (environment)."""
    cfg = config if isinstance(config, Config) else Config.from_env()
    if isinstance(config, dict):
        cfg = cfg.with_overrides(config)
    cfg.validate()
    security.configure_logging(cfg.log_level)
    for name in NOISY_LOGGERS:                                            # third-party DEBUG logs can contain document text
        logging.getLogger(name).setLevel(logging.WARNING)

    app = Flask(__name__, static_folder=str(BASE_DIR / "static"), template_folder=str(BASE_DIR / "templates"))
    app.config.update(
        SECRET_KEY=cfg.secret_key, TESTING=cfg.testing, GOOGLE_FONTS=cfg.google_fonts,
        SESSION_COOKIE_NAME="vh_session", SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cfg.force_https, PERMANENT_SESSION_LIFETIME=timedelta(days=cfg.retention_days),
        MAX_CONTENT_LENGTH=(max(cfg.max_upload_mb, cfg.max_audio_mb) + 1) * 1024 * 1024, JSON_AS_ASCII=False,
        JSONIFY_PRETTYPRINT_REGULAR=False, TEMPLATES_AUTO_RELOAD=cfg.debug,
    )
    app.json.ensure_ascii = False
    if cfg.trust_proxy:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)    # type: ignore[method-assign]
    app.extensions["vh"] = build_services(cfg)
    s = app.extensions["vh"]
    headers = security.security_headers(https=cfg.force_https, google_fonts=cfg.google_fonts)

    # ---- request hooks -------------------------------------------------------------------
    @app.before_request
    def _guard() -> Response | None:
        g.t0 = time.monotonic()
        g.lang = i18n.normalize_language(session.get("lang") or request.args.get("lang") or "en")
        path = request.path
        if not path.startswith("/api/"):
            return None
        ok, retry = s.limiter.check(_bucket(path, request.method), request.remote_addr or "?",
                                    {"chat": cfg.rate_limit_chat, "upload": cfg.rate_limit_upload, "auth": cfg.rate_limit_auth, "tts": cfg.rate_limit_tts}.get(_bucket(path, request.method), cfg.rate_limit_default))
        if not ok:
            resp = error_response("rate_limit", 429)
            resp.headers["Retry-After"] = str(retry)
            return resp
        if request.method not in security.SAFE_METHODS and not security.csrf_ok(session, request.headers.get(security.CSRF_HEADER)):
            return error_response("csrf", 403)
        return None

    @app.after_request
    def _headers(resp: Response) -> Response:
        for k, v in headers.items():
            resp.headers.setdefault(k, v)
        if request.path.startswith("/api/") or request.path.startswith(("/summary", "/history")):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---- errors ----------------------------------------------------------------------------
    @app.errorhandler(HTTPException)
    def _http_error(exc: HTTPException) -> Response:
        code = {400: "bad_request", 403: "forbidden", 404: "not_found", 405: "method_not_allowed", 413: "too_large", 415: "bad_request",
                429: "rate_limit"}.get(exc.code or 500, "error")
        if not request.path.startswith("/api/") and exc.code == 404:
            from flask import render_template
            return Response(render_template("error.html", **error_context("not_found")), 404)
        return error_response(code, exc.code or 500)

    @app.errorhandler(security.AuthRequired)
    def _auth_required(_exc: security.AuthRequired) -> Response:
        return error_response("login_required", 401)

    @app.errorhandler(Exception)
    def _unexpected(exc: Exception) -> Response:
        log.error("unhandled error on %s %s: %s", request.method, request.path, type(exc).__name__, exc_info=cfg.debug)
        return error_response("error", 500)

    from blueprints.api import bp as api_bp
    from blueprints.auth import bp as auth_bp
    from blueprints.web import bp as web_bp
    app.register_blueprint(api_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(web_bp)
    _register_cli(app)
    if not cfg.testing and not os.environ.get("VERCEL"):
        _start_purge_thread(s)
    return app


_ERROR_UI = {"csrf": "error_csrf", "rate_limit": "error_rate_limit", "too_large": "error_too_large", "not_found": "error_not_found",
             "session_missing": "error_session_missing", "text_empty": "error_text_empty", "error": "error_generic", "bad_request": "error_generic",
             "forbidden": "error_csrf", "method_not_allowed": "error_generic", "login_required": "error_login_required",
             "invalid_credentials": "error_invalid_credentials", "login_locked": "error_login_locked", "email_taken": "error_email_taken",
             "invalid_email": "error_invalid_email", "weak_password": "error_weak_password", "name_required": "error_name_required"}


def error_context(code: str) -> dict[str, str]:
    lang = getattr(g, "lang", "en")
    return {"lang": lang, "message": i18n.ui(lang, _ERROR_UI.get(code, "error_generic")), "code": code, "page": "error",
            "html_lang": i18n.get_language(lang).data["meta"]["html_lang"], "ui": i18n.ui_bundle(lang)}


def error_response(code: str, status: int, message: str | None = None, **extra: Any) -> Response:
    """Uniform JSON error: ``{"error": {"code", "message"}}`` with the message in the patient's language."""
    lang = getattr(g, "lang", "en")
    ui_key = _ERROR_UI.get(code, "error_generic")
    params = {"max_mb": svc().cfg.max_upload_mb, "max_seconds": int(svc().cfg.max_audio_seconds), "file": ""}
    resp = jsonify({"error": {"code": code, "message": message or i18n.ui(lang, ui_key, **params), **extra}})
    resp.status_code = status
    return resp


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------
def _start_purge_thread(s: Services, every_s: int = 3600) -> None:
    def loop() -> None:
        while True:
            try:
                out = s.storage.purge_expired()
                if out["sessions"]:
                    log.info("retention purge removed %d consultations", out["sessions"])
            except Exception as exc:  # noqa: BLE001
                log.warning("retention purge failed: %s", type(exc).__name__)
            time.sleep(every_s)

    threading.Thread(target=loop, name="purge", daemon=True).start()


def dependency_report(s: Services) -> dict[str, Any]:
    """Status of every dependency (no secrets, no PHI) -- used by ``/api/health`` and ``flask check``."""
    langs = documents.tesseract_languages()
    want = [x for x in s.cfg.tesseract_langs.split("+") if x]
    problems = i18n.completeness_report()
    return {
        "database": s.storage.ping(),
        "asr": s.asr.health(),
        "llm": s.llm.health(),
        "ocr": {"tesseract": bool(langs), "languages": list(langs), "missing_languages": [x for x in want if x not in langs]},
        "libreoffice": bool(shutil.which("soffice") or shutil.which("libreoffice")),
        "languages": {"supported": i18n.supported_codes(), "complete": not any(v["missing"] or v["extra"] for v in problems.values())},
        "alerts": [n.name for n in s.alerts.notifiers],
        "tts": s.tts.health(),
    }


def overall_status(report: dict[str, Any]) -> str:
    if not report["database"]:
        return "down"
    degraded = (not report["asr"].get("ffmpeg") or not report["asr"].get("primary_available") or not report["ocr"]["tesseract"]
                or not report["libreoffice"] or not report["llm"]["enabled"] or not report["languages"]["complete"])
    return "degraded" if degraded else "ok"


def _register_cli(app: Flask) -> None:
    @app.cli.command("purge")
    def purge_cmd() -> None:
        """Delete consultations past their retention period (and their files)."""
        click.echo(svc().storage.purge_expired())

    @app.cli.command("check-languages")
    def check_languages_cmd() -> None:
        """Verify every language file has the same schema as English (data-only language support)."""
        report = i18n.completeness_report()
        bad = {k: v for k, v in report.items() if v["missing"] or v["extra"]}
        click.echo("all languages complete" if not bad else bad)
        raise SystemExit(1 if bad else 0)

    @app.cli.command("check")
    def check_cmd() -> None:
        """Print the status of every dependency."""
        rep = dependency_report(svc())
        click.echo(f"status: {overall_status(rep)}")
        click.echo(rep)


if __name__ == "__main__":  # pragma: no cover - development server
    import os
    try:
        application = create_app()
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}")
    application.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "5000")), debug=False, use_reloader=False)
