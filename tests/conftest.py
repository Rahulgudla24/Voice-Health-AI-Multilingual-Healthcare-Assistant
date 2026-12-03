"""Shared fixtures.  Tests never touch ``instance/`` or the network."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Make sure a developer's real .env / API key can never leak into the test run.
for _var in ("GEMINI_API_KEY", "ENCRYPTION_KEY", "SECRET_KEY", "ASR_ENGINE", "APP_DEBUG"):
    os.environ.pop(_var, None)


@pytest.fixture()
def crypto():
    from modules.security import Crypto
    return Crypto(Crypto.generate_key())


@pytest.fixture()
def storage(tmp_path, crypto):
    from modules.storage import Storage
    return Storage(str(tmp_path / "t.db"), str(tmp_path / "uploads"), crypto, retention_days=30)


# ---------------------------------------------------------------------------
# Config + synthetic audio helpers (no real patient data anywhere)
# ---------------------------------------------------------------------------
@pytest.fixture()
def cfg(tmp_path):
    from config import Config
    from modules.security import Crypto
    return Config(testing=True, debug=True, secret_key="test-secret-" + "x" * 24, encryption_key=Crypto.generate_key(),
                  database_path=str(tmp_path / "app.db"), upload_dir=str(tmp_path / "uploads"),
                  asr_engine="mock", llm_enabled=False, gemini_api_key="")


def make_wav(seconds: float = 2.0, kind: str = "speechlike", sr: int = 16000, lead: float = 0.0, tail: float = 0.0) -> bytes:
    """Synthetic WAV: ``speechlike`` = amplitude-modulated harmonics + noise, ``silence``, ``tone``."""
    import io
    import wave

    import numpy as np

    rng = np.random.default_rng(7)
    n = int(seconds * sr)
    t = np.arange(n) / sr
    if kind == "silence":
        x = rng.normal(0, 1e-4, n)
    elif kind == "tone":
        x = 0.4 * np.sin(2 * np.pi * 440 * t)
    else:
        env = 0.5 * (1 + np.sin(2 * np.pi * 3.5 * t))
        x = env * (0.3 * np.sin(2 * np.pi * 140 * t) + 0.2 * np.sin(2 * np.pi * 280 * t) + 0.1 * np.sin(2 * np.pi * 560 * t))
        x += rng.normal(0, 0.003, n)
    x = np.concatenate([rng.normal(0, 1e-4, int(lead * sr)), x, rng.normal(0, 1e-4, int(tail * sr))])
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


def encode_audio(wav: bytes, fmt: str) -> bytes:
    """Re-encode WAV bytes with ffmpeg (``webm``/``ogg``/``mp3``/``m4a``) like a browser would."""
    import subprocess
    import tempfile

    codec = {"webm": ["-c:a", "libopus"], "ogg": ["-c:a", "libvorbis"], "mp3": ["-c:a", "libmp3lame"], "m4a": ["-c:a", "aac"]}[fmt]
    with tempfile.TemporaryDirectory() as d:
        src, dst = f"{d}/in.wav", f"{d}/out.{fmt}"
        open(src, "wb").write(wav)
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", src, *codec, dst], check=True)
        return open(dst, "rb").read()


@pytest.fixture()
def audio():
    return type("Audio", (), {"wav": staticmethod(make_wav), "encode": staticmethod(encode_audio)})


# ---------------------------------------------------------------------------
# Flask app + client helpers (integration tests)
# ---------------------------------------------------------------------------
class ApiClient:
    """Thin wrapper over Flask's test client that keeps the CSRF token and JSON plumbing out of the tests."""

    def __init__(self, app):
        self.app = app
        self.http = app.test_client()
        self.csrf = None

    def boot(self, consent=True, **consent_fields):
        r = self.http.get("/api/bootstrap")
        self.csrf = r.get_json()["csrf"]
        if consent:
            self.post("/api/consent", {"accept": True, **consent_fields})
        return r.get_json()

    def _h(self, extra=None):
        h = {"X-CSRF-Token": self.csrf} if self.csrf else {}
        h.update(extra or {})
        return h

    def get(self, url, **kw):
        return self.http.get(url, **kw)

    def post(self, url, data=None, **kw):
        return self.http.post(url, json=data, headers=self._h(), **kw)

    def patch(self, url, data=None):
        return self.http.patch(url, json=data, headers=self._h())

    def delete(self, url):
        return self.http.delete(url, headers=self._h())

    def multipart(self, url, fields, method="post"):
        return getattr(self.http, method)(url, data=fields, headers=self._h(), content_type="multipart/form-data")

    def start(self, **body):
        r = self.post("/api/session", body)
        assert r.status_code == 201, r.get_json()
        return r.get_json()

    def say(self, sid, text="", **kw):
        r = self.post("/api/chat", {"session_id": sid, "text": text, **kw})
        assert r.status_code == 200, r.get_json()
        return r.get_json()


@pytest.fixture()
def app(tmp_path, cfg):
    from app import create_app
    a = create_app(cfg)
    yield a
    a.extensions["vh"].docs.shutdown()


@pytest.fixture()
def api(app):
    c = ApiClient(app)
    c.boot()
    return c


@pytest.fixture()
def login_app(tmp_path, cfg):
    """An app that requires sign-in (the production default)."""
    from app import create_app
    a = create_app(cfg.with_overrides({"require_login": True, "rate_limit_auth": "1000/minute"}))
    yield a
    a.extensions["vh"].docs.shutdown()
