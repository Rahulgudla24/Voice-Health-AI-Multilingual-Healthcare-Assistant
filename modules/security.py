"""Security primitives: field-level encryption, CSRF, rate limiting, headers, safe logging.

Design notes
------------
* ``Crypto`` wraps Fernet/MultiFernet.  ``ENCRYPTION_KEY`` may hold several comma-separated
  keys; the first encrypts, all decrypt (key rotation).
* ``RateLimiter`` is an in-process sliding-window limiter.  It is correct for a single
  process; put a shared store (Redis) behind the same interface when scaling out.
* Logging never receives symptom text, transcripts or document content: use
  :func:`log_event` (scalar, whitelisted fields only) and :class:`RedactingFilter` as a
  second line of defence.
"""
from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import threading
import time
import unicodedata
import uuid
from collections import defaultdict, deque
from typing import Any, Callable, Iterable, Mapping

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Encryption
# ---------------------------------------------------------------------------
class CryptoError(RuntimeError):
    """Raised for invalid keys or undecryptable data."""


class Crypto:
    """Symmetric encryption for database fields and uploaded files."""

    def __init__(self, key_spec: str) -> None:
        keys = [k.strip() for k in (key_spec or "").split(",") if k.strip()]
        if not keys:
            raise CryptoError("ENCRYPTION_KEY is empty")
        try:
            self._fernet = MultiFernet([Fernet(k.encode()) for k in keys])
        except (ValueError, TypeError) as exc:
            raise CryptoError("ENCRYPTION_KEY is not a valid Fernet key (use scripts/generate_keys.py)") from exc

    @staticmethod
    def generate_key() -> str:
        return Fernet.generate_key().decode()

    def encrypt_bytes(self, data: bytes) -> bytes:
        return self._fernet.encrypt(data)

    def decrypt_bytes(self, token: bytes) -> bytes:
        try:
            return self._fernet.decrypt(token)
        except InvalidToken as exc:
            raise CryptoError("Data could not be decrypted (wrong key or corrupted)") from exc

    def encrypt_text(self, text: str | None) -> str | None:
        if text is None:
            return None
        return self.encrypt_bytes(text.encode("utf-8")).decode("ascii")

    def decrypt_text(self, token: str | None) -> str | None:
        if token is None:
            return None
        return self.decrypt_bytes(token.encode("ascii")).decode("utf-8")

    def encrypt_json(self, obj: Any) -> str:
        return self.encrypt_bytes(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii")

    def decrypt_json(self, token: str | None) -> Any:
        if token is None:
            return None
        return json.loads(self.decrypt_bytes(token.encode("ascii")).decode("utf-8"))


# ---------------------------------------------------------------------------
# CSRF (session-bound synchroniser token, sent in the X-CSRF-Token header)
# ---------------------------------------------------------------------------
CSRF_SESSION_KEY = "_csrf"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def issue_csrf_token(session: Any) -> str:
    """Return the session's CSRF token, creating it on first use."""
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def csrf_ok(session: Any, presented: str | None) -> bool:
    """Constant-time comparison of the presented token with the session token."""
    expected = session.get(CSRF_SESSION_KEY)
    if not expected or not presented:
        return False
    return hmac.compare_digest(str(expected), str(presented))


# ---------------------------------------------------------------------------
# Accounts: passwords, e-mail normalisation, login throttle
# ---------------------------------------------------------------------------
class AuthRequired(Exception):
    """Raised when an endpoint needs a signed-in user and there is none."""


_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s.]{2,63}$")
MIN_PASSWORD, MAX_PASSWORD = 8, 128
_COMMON_PASSWORDS = frozenset({
    "password", "password1", "password123", "12345678", "123456789", "1234567890", "qwertyui", "qwerty123", "iloveyou", "11111111",
    "abc12345", "admin123", "welcome1", "letmein1", "passw0rd", "00000000", "88888888", "123123123", "asdfghjk", "india123", "test1234",
})


def normalize_email(email: Any) -> str:
    """Lower-cased, trimmed, NFKC-normalised e-mail ('' if not a string)."""
    return unicodedata.normalize("NFKC", email).strip().lower() if isinstance(email, str) else ""


def valid_email(email: str) -> bool:
    return len(email) <= 254 and bool(_EMAIL_RE.match(email))


def password_problem(password: Any, email: str = "", name: str = "") -> str | None:
    """``None`` if acceptable, else a code: ``too_short`` | ``too_long`` | ``too_common`` | ``too_similar``."""
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        return "too_short"
    if len(password) > MAX_PASSWORD:
        return "too_long"
    low = password.lower()
    if low in _COMMON_PASSWORDS or len(set(low)) < 3:
        return "too_common"
    local = email.split("@")[0]
    if low == email or (len(local) >= 4 and low == local) or (name and low == name.strip().lower()):
        return "too_similar"
    return None


def hash_password(password: str) -> str:
    """scrypt (via werkzeug): salted, memory-hard, self-describing so parameters can change later."""
    from werkzeug.security import generate_password_hash
    return generate_password_hash(password, method="scrypt")


def check_password(stored_hash: str | None, password: str) -> bool:
    """Constant-work check: an unknown account is verified against a dummy hash so timing does not reveal it."""
    from werkzeug.security import check_password_hash
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(12))
    ok = check_password_hash(stored_hash or _DUMMY_HASH, password if isinstance(password, str) else "")
    return bool(stored_hash) and ok


_DUMMY_HASH: str | None = None


class LoginThrottle:
    """Per-account lock-out: ``max_fails`` failed sign-ins within ``window`` seconds block that account for the rest of the window.

    Keyed by an opaque account key (the e-mail blind index), so the e-mail itself is never held.  In-process, like :class:`RateLimiter`.
    """

    def __init__(self, max_fails: int = 5, window: int = 900, clock: Callable[[], float] = time.monotonic) -> None:
        self.max_fails, self.window, self._clock = max_fails, window, clock
        self._fails: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _trim(self, key: str, now: float) -> deque[float]:
        q = self._fails[key]
        while q and now - q[0] >= self.window:
            q.popleft()
        return q

    def blocked_for(self, key: str) -> int:
        """Seconds until sign-in is allowed again (0 = allowed)."""
        now = self._clock()
        with self._lock:
            q = self._trim(key, now)
            return max(1, int(self.window - (now - q[0])) + 1) if len(q) >= self.max_fails else 0

    def failure(self, key: str) -> None:
        now = self._clock()
        with self._lock:
            self._trim(key, now).append(now)
            if len(self._fails) > 10_000:
                for k in [k for k, v in self._fails.items() if not v or now - v[-1] >= self.window]:
                    self._fails.pop(k, None)

    def success(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------
_UNITS = {"second": 1, "sec": 1, "s": 1, "minute": 60, "min": 60, "m": 60, "hour": 3600, "h": 3600, "day": 86400, "d": 86400}


def parse_rate(spec: str) -> tuple[int, int]:
    """Parse ``"20/minute"`` (or ``"5/10 seconds"``) into ``(count, window_seconds)``."""
    m = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)?\s*([a-zA-Z]+?)s?\s*", spec or "")
    if not m or m.group(3).lower() not in _UNITS:
        raise ValueError(f"Invalid rate limit: {spec!r}")
    count = int(m.group(1))
    window = int(m.group(2) or 1) * _UNITS[m.group(3).lower()]
    if count < 1 or window < 1:
        raise ValueError(f"Invalid rate limit: {spec!r}")
    return count, window


class RateLimiter:
    """Thread-safe sliding-window limiter keyed by ``(bucket, client)``."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._clock = clock

    def check(self, bucket: str, client: str, spec: str) -> tuple[bool, int]:
        """Record a hit; return ``(allowed, retry_after_seconds)``."""
        count, window = parse_rate(spec)
        now = self._clock()
        key = (bucket, client)
        with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] >= window:
                hits.popleft()
            if len(hits) >= count:
                return False, max(1, int(window - (now - hits[0])) + 1)
            hits.append(now)
            if len(self._hits) > 10_000:  # opportunistic cleanup of idle keys
                for k in [k for k, v in self._hits.items() if not v or now - v[-1] >= 3600]:
                    self._hits.pop(k, None)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


# ---------------------------------------------------------------------------
# HTTP security headers
# ---------------------------------------------------------------------------
def security_headers(*, https: bool, google_fonts: bool = False) -> dict[str, str]:
    """Headers applied to every response."""
    style_src = "'self'"
    font_src = "'self'"
    if google_fonts:
        style_src += " https://fonts.googleapis.com"
        font_src += " https://fonts.gstatic.com"
    csp = "; ".join([
        "default-src 'self'",
        "script-src 'self'",
        f"style-src {style_src}",
        f"font-src {font_src}",
        "img-src 'self' data: blob:",
        "media-src 'self' blob:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ])
    headers = {
        "Content-Security-Policy": csp,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "microphone=(self), camera=(self), geolocation=()",
        "Cross-Origin-Opener-Policy": "same-origin",
    }
    if https:
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return headers


# ---------------------------------------------------------------------------
# Input hygiene
# ---------------------------------------------------------------------------
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f‪-‮⁦-⁩]")
_UUID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def clean_text(value: Any, max_len: int = 2000) -> str:
    """Normalise untrusted user text: str only, NFC, no control/bidi-override chars, bounded."""
    if not isinstance(value, str):
        return ""
    value = unicodedata.normalize("NFC", value)
    value = _CONTROL.sub("", value).strip()
    return value[:max_len]


def valid_id(value: Any) -> bool:
    """True for ids produced by :func:`new_id`."""
    return isinstance(value, str) and bool(_UUID_RE.match(value))


def new_id() -> str:
    """128-bit random URL-safe identifier."""
    return secrets.token_urlsafe(16)


def random_filename(suffix: str = ".bin") -> str:
    """Random on-disk name (never derived from user input)."""
    return uuid.uuid4().hex + suffix


_BAD_NAME = re.compile(r"[^\w.\- ()ऀ-ൿ]", re.UNICODE)


def sanitize_filename(name: Any, max_len: int = 80) -> str:
    """Display-safe version of an uploaded file name (no paths, no odd characters)."""
    if not isinstance(name, str):
        return "file"
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = unicodedata.normalize("NFC", _CONTROL.sub("", name))
    name = _BAD_NAME.sub("_", name).strip(" .")
    name = re.sub(r"\.{2,}", ".", name)
    if not name:
        return "file"
    if len(name) > max_len:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: max_len - len(ext) - 1] + "." + ext) if dot and len(ext) <= 8 else name[:max_len]
    return name


# ---------------------------------------------------------------------------
# Logging without PHI
# ---------------------------------------------------------------------------
_PHI_PATTERNS = [
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (re.compile(r"(?<!\d)(?:\+?\d[\d\s-]{8,}\d)(?!\d)"), "[number]"),
]
# Any run of Indic-script characters in a log line is treated as patient text.
_INDIC_RUN = re.compile(r"[ऀ-ൿ]{2,}")


class RedactingFilter(logging.Filter):
    """Scrub emails, long numbers and regional-script text from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # pragma: no cover - malformed log call
            return True
        for pattern, repl in _PHI_PATTERNS:
            msg = pattern.sub(repl, msg)
        msg = _INDIC_RUN.sub("[text]", msg)
        record.msg, record.args = msg, ()
        return True


def configure_logging(level: str = "INFO") -> None:
    """Install a redacting handler on the root logger (idempotent)."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    for handler in root.handlers:
        if getattr(handler, "_vh_redacting", False):
            return
    handler = logging.StreamHandler()
    handler._vh_redacting = True  # type: ignore[attr-defined]
    handler.addFilter(RedactingFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)


_SAFE_SCALAR = (int, float, bool, type(None))


def log_event(logger: logging.Logger, event: str, level: int = logging.INFO, **fields: Any) -> None:
    """Structured, PHI-free log line.  Only numbers, booleans and short ``[a-z0-9_.:-]`` strings are kept."""
    parts = []
    for key, value in fields.items():
        if isinstance(value, _SAFE_SCALAR):
            parts.append(f"{key}={value}")
        elif isinstance(value, str) and re.fullmatch(r"[a-z0-9_.:\-]{0,48}", value):
            parts.append(f"{key}={value}")
        elif isinstance(value, Iterable) and not isinstance(value, (str, bytes, Mapping)):
            items = [str(v) for v in value if isinstance(v, str) and re.fullmatch(r"[a-z0-9_.:\- ]{0,40}", v)]
            parts.append(f"{key}=[{','.join(items[:12])}]")
        else:
            parts.append(f"{key}=<redacted>")
    logger.log(level, "%s %s", event, " ".join(parts))
