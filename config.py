"""Central configuration, read from environment variables (and ``.env``).

Nothing secret has a default.  In non-debug mode the application refuses to start
without ``SECRET_KEY`` and ``ENCRYPTION_KEY`` (see :meth:`Config.validate`).
In debug mode, throw-away development keys are generated once and kept in
``instance/dev_keys.json`` so a local database stays readable between restarts.
"""
from __future__ import annotations

import json
import os
import secrets
import stat
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping

try:  # python-dotenv is optional at import time; requirements.txt installs it
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - exercised only on a bare interpreter
    def load_dotenv(*_a: Any, **_k: Any) -> bool:
        return False

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
DATA_DIR = BASE_DIR / "data"


class ConfigError(RuntimeError):
    """Raised when the configuration is unsafe or incomplete."""


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(value: str | None, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except ValueError:
        raise ConfigError(f"Expected an integer, got {value!r}") from None


def _float(value: str | None, default: float) -> float:
    try:
        return float(value) if value not in (None, "") else default
    except ValueError:
        raise ConfigError(f"Expected a number, got {value!r}") from None


@dataclass
class Config:
    """Typed application settings.  Build with :meth:`from_env`."""

    # --- core / security -------------------------------------------------
    debug: bool = False
    testing: bool = False
    secret_key: str = ""
    encryption_key: str = ""            # one Fernet key, or several separated by commas (rotation)
    force_https: bool = False           # sets Secure cookies + HSTS
    trust_proxy: bool = False           # honour X-Forwarded-* (behind nginx etc.)
    retention_days: int = 30
    require_login: bool = False         # True = nobody can start a consultation without an account (the from_env default)
    # --- storage ---------------------------------------------------------
    database_path: str = str(INSTANCE_DIR / "voice_health.db")
    upload_dir: str = str(INSTANCE_DIR / "uploads")
    database_url: str = ""
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_storage_bucket: str = "nivaran-documents"
    # --- limits ----------------------------------------------------------
    max_upload_mb: int = 10
    max_audio_mb: int = 15
    max_audio_seconds: float = 120.0
    min_audio_seconds: float = 0.6
    max_text_chars: int = 2000
    rate_limit_default: str = "120/minute"
    rate_limit_chat: str = "30/minute"
    rate_limit_upload: str = "10/minute"
    rate_limit_auth: str = "10/minute"      # sign-in / registration attempts per client address
    rate_limit_tts: str = "90/minute"       # spoken-sentence requests per client address
    # --- ASR -------------------------------------------------------------
    asr_engine: str = "auto"            # auto | whisper | mock
    whisper_model: str = "small"
    whisper_device: str = "auto"
    whisper_compute_type: str = "int8"
    asr_langid: bool = False            # experimental: identify the language in a separate Whisper pass before decoding (off = Whisper's own detection)
    stt_default: str = "auto"           # which engine the microphone uses until the user chooses: auto | server | browser
    asr_confidence_threshold: float = 0.55
    language_confidence_min: float = 0.60
    # --- spoken replies (server voice for languages the browser cannot speak) -----
    tts_engine: str = "auto"            # auto | edge | gtts | off (mock in debug/testing)
    tts_max_chars: int = 600
    # --- LLM -------------------------------------------------------------
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.6-flash"
    gemini_api_base: str = "https://generativelanguage.googleapis.com/v1beta"
    llm_enabled: bool = True
    llm_timeout_seconds: float = 15.0
    llm_retries: int = 2
    gemini_audio_stt: bool = False      # use Gemini as a secondary STT engine when a key exists
    gemini_vision_ocr: bool = False     # use Gemini vision as a secondary OCR path
    # --- dialogue / risk -------------------------------------------------
    max_followup_turns: int = 6
    default_country: str = "IN"
    # --- documents / OCR -------------------------------------------------
    ocr_max_pages: int = 10
    tesseract_langs: str = "eng+tam+tel+hin+kan+mal"
    # --- alerts ----------------------------------------------------------
    alert_notifier: str = "log"         # log | webhook | email
    alert_webhook_url: str = ""
    alert_email_to: str = ""
    alert_smtp_host: str = ""
    alert_smtp_port: int = 587
    alert_smtp_user: str = ""
    alert_smtp_password: str = ""
    alert_email_from: str = "voice-health-ai@localhost"
    # --- UI --------------------------------------------------------------
    google_fonts: bool = False          # load Noto from Google Fonts (privacy trade-off)
    log_level: str = "INFO"
    extra: dict[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------------
    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, load_env_file: bool = True) -> "Config":
        """Create a configuration from ``env`` (defaults to ``os.environ`` after loading ``.env``)."""
        if env is None:
            if load_env_file:
                load_dotenv(BASE_DIR / ".env")
            env = os.environ
        g = env.get
        gemini_key = g("GEMINI_API_KEY", "").strip()
        return cls(
            debug=_bool(g("APP_DEBUG"), False),
            testing=_bool(g("APP_TESTING"), False),
            secret_key=g("SECRET_KEY", "").strip(),
            encryption_key=g("ENCRYPTION_KEY", "").strip(),
            force_https=_bool(g("FORCE_HTTPS"), False),
            trust_proxy=_bool(g("TRUST_PROXY"), False),
            retention_days=_int(g("RETENTION_DAYS"), 30),
            require_login=_bool(g("REQUIRE_LOGIN"), True),
            database_path=g("DATABASE_PATH", str(INSTANCE_DIR / "voice_health.db")),
            upload_dir=g("UPLOAD_DIR", str(INSTANCE_DIR / "uploads")),
            database_url=g("DATABASE_URL", "").strip(),
            supabase_url=g("SUPABASE_URL", "").strip().rstrip("/"),
            supabase_service_role_key=g("SUPABASE_SERVICE_ROLE_KEY", "").strip(),
            supabase_storage_bucket=g("SUPABASE_STORAGE_BUCKET", "nivaran-documents").strip(),
            max_upload_mb=_int(g("MAX_UPLOAD_MB"), 10),
            max_audio_mb=_int(g("MAX_AUDIO_MB"), 15),
            max_audio_seconds=_float(g("MAX_AUDIO_SECONDS"), 120.0),
            min_audio_seconds=_float(g("MIN_AUDIO_SECONDS"), 0.6),
            max_text_chars=_int(g("MAX_TEXT_CHARS"), 2000),
            rate_limit_default=g("RATE_LIMIT_DEFAULT", "120/minute"),
            rate_limit_chat=g("RATE_LIMIT_CHAT", "30/minute"),
            rate_limit_upload=g("RATE_LIMIT_UPLOAD", "10/minute"),
            rate_limit_auth=g("RATE_LIMIT_AUTH", "10/minute"),
            rate_limit_tts=g("RATE_LIMIT_TTS", "90/minute"),
            tts_engine=g("TTS_ENGINE", "auto").strip().lower(),
            tts_max_chars=_int(g("TTS_MAX_CHARS"), 600),
            asr_engine=g("ASR_ENGINE", "auto").strip().lower(),
            whisper_model=g("WHISPER_MODEL", "small").strip(),
            whisper_device=g("WHISPER_DEVICE", "auto").strip(),
            whisper_compute_type=g("WHISPER_COMPUTE_TYPE", "int8").strip(),
            asr_langid=_bool(g("ASR_LANGID"), False),
            stt_default=g("STT_DEFAULT", "auto").strip().lower(),
            asr_confidence_threshold=_float(g("ASR_CONFIDENCE_THRESHOLD"), 0.55),
            language_confidence_min=_float(g("LANGUAGE_CONFIDENCE_MIN"), 0.60),
            gemini_api_key=gemini_key,
            gemini_model=g("GEMINI_MODEL", "gemini-3.6-flash").strip(),
            gemini_api_base=g("GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta").rstrip("/"),
            llm_enabled=_bool(g("LLM_ENABLED"), True) and bool(gemini_key),
            llm_timeout_seconds=_float(g("LLM_TIMEOUT_SECONDS"), 15.0),
            llm_retries=_int(g("LLM_RETRIES"), 2),
            gemini_audio_stt=_bool(g("GEMINI_AUDIO_STT"), False),
            gemini_vision_ocr=_bool(g("GEMINI_VISION_OCR"), False),
            max_followup_turns=_int(g("MAX_FOLLOWUP_TURNS"), 6),
            default_country=g("DEFAULT_COUNTRY", "IN").strip().upper() or "IN",
            ocr_max_pages=_int(g("OCR_MAX_PAGES"), 10),
            tesseract_langs=g("TESSERACT_LANGS", "eng+tam+tel+hin+kan+mal").strip(),
            alert_notifier=g("ALERT_NOTIFIER", "log").strip().lower(),
            alert_webhook_url=g("ALERT_WEBHOOK_URL", "").strip(),
            alert_email_to=g("ALERT_EMAIL_TO", "").strip(),
            alert_smtp_host=g("ALERT_SMTP_HOST", "").strip(),
            alert_smtp_port=_int(g("ALERT_SMTP_PORT"), 587),
            alert_smtp_user=g("ALERT_SMTP_USER", "").strip(),
            alert_smtp_password=g("ALERT_SMTP_PASSWORD", ""),
            alert_email_from=g("ALERT_EMAIL_FROM", "voice-health-ai@localhost").strip(),
            google_fonts=_bool(g("GOOGLE_FONTS"), False),
            log_level=g("LOG_LEVEL", "INFO").strip().upper(),
        )

    # ------------------------------------------------------------------
    def with_overrides(self, overrides: Mapping[str, Any] | None) -> "Config":
        """Return a copy with ``overrides`` applied (unknown keys raise :class:`ConfigError`)."""
        data = {f.name: getattr(self, f.name) for f in fields(self)}
        for key, value in (overrides or {}).items():
            if key not in data:
                raise ConfigError(f"Unknown config option: {key}")
            data[key] = value
        return Config(**data)

    # ------------------------------------------------------------------
    def validate(self) -> "Config":
        """Fail closed: refuse unsafe production configuration.

        In debug/testing mode missing keys are replaced by development keys.
        """
        if not (self.debug or self.testing):
            missing = [n for n, v in (("SECRET_KEY", self.secret_key), ("ENCRYPTION_KEY", self.encryption_key)) if not v]
            if missing:
                raise ConfigError(
                    "Refusing to start without " + " and ".join(missing)
                    + ". Run `python scripts/generate_keys.py` and put the values in .env "
                    "(or set APP_DEBUG=1 for local development)."
                )
        else:
            if not self.secret_key or not self.encryption_key:
                dev = _dev_keys(testing=self.testing)
                self.secret_key = self.secret_key or dev["SECRET_KEY"]
                self.encryption_key = self.encryption_key or dev["ENCRYPTION_KEY"]
        if self.database_url and not (self.supabase_url and self.supabase_service_role_key):
            raise ConfigError("DATABASE_URL requires SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY for encrypted document storage")
        if os.environ.get("VERCEL") and not self.database_url:
            raise ConfigError("DATABASE_URL is required on Vercel; SQLite on the serverless filesystem is not persistent")
        if os.environ.get("VERCEL") and not self.supabase_storage_bucket:
            raise ConfigError("SUPABASE_STORAGE_BUCKET is required on Vercel")
        if self.asr_engine not in {"auto", "whisper", "mock"}:
            raise ConfigError("ASR_ENGINE must be auto, whisper or mock")
        if self.asr_engine == "mock" and not (self.debug or self.testing):
            raise ConfigError("ASR_ENGINE=mock is only allowed in debug/testing mode")
        if self.stt_default not in {"auto", "server", "browser"}:
            raise ConfigError("STT_DEFAULT must be auto, server or browser")
        if self.tts_engine not in {"auto", "edge", "gtts", "off", "mock"}:
            raise ConfigError("TTS_ENGINE must be auto, edge, gtts or off")
        if self.tts_engine == "mock" and not (self.debug or self.testing):
            raise ConfigError("TTS_ENGINE=mock is only allowed in debug/testing mode")
        if self.alert_notifier not in {"log", "webhook", "email"}:
            raise ConfigError("ALERT_NOTIFIER must be log, webhook or email")
        if self.max_followup_turns < 0 or self.retention_days < 1 or self.max_upload_mb < 1:
            raise ConfigError("MAX_FOLLOWUP_TURNS must be >= 0, RETENTION_DAYS >= 1, MAX_UPLOAD_MB >= 1")
        return self


def _dev_keys(testing: bool = False) -> dict[str, str]:
    """Generate (or load) development-only keys.  Never used in production mode."""
    from cryptography.fernet import Fernet

    if testing:  # tests get fresh in-memory keys and never touch the instance dir
        return {"SECRET_KEY": secrets.token_hex(32), "ENCRYPTION_KEY": Fernet.generate_key().decode()}
    path = INSTANCE_DIR / "dev_keys.json"
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        pass
    keys = {"SECRET_KEY": secrets.token_hex(32), "ENCRYPTION_KEY": Fernet.generate_key().decode()}
    INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(keys), "utf-8")
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:  # pragma: no cover - Windows
        pass
    return keys
