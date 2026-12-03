"""Server-side text-to-speech: the fallback for devices whose browser has no Tamil/Telugu/Hindi/Kannada/Malayalam voice.

The browser's own voices are always tried first (they are free, private and work offline).  Many desktop browsers ship
no voice for the Indian languages, so without this module the patient only gets text.  Engines (all optional pip installs):

* ``edge``  -- ``edge-tts`` (Microsoft neural voices, online, no API key).
* ``gtts``  -- ``gTTS`` (Google Translate voices, online, no API key).
* ``mock``  -- a short generated tone; tests and demos only.

Both real engines send the *spoken sentence* to the vendor.  The app only ever sends its own wording (questions, advice,
the assessment summary) -- never the patient's name, e-mail or documents -- and it tells the patient so.
``TTS_ENGINE=off`` disables the module (text and browser voices only).  Nothing here is needed to run the app.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import math
import re
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
import wave
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Protocol

from config import Config
from modules import i18n

log = logging.getLogger(__name__)

# One voice per supported language and engine.  A new language file needs an entry here (a test enforces it).
EDGE_VOICES = {"en": "en-IN-NeerjaNeural", "hi": "hi-IN-SwaraNeural", "ta": "ta-IN-PallaviNeural",
               "te": "te-IN-ShrutiNeural", "kn": "kn-IN-SapnaNeural", "ml": "ml-IN-SobhanaNeural"}
GTTS_LANGS = {"en": "en", "hi": "hi", "ta": "ta", "te": "te", "kn": "kn", "ml": "ml"}


class TtsError(Exception):
    """``code``: ``unavailable`` (nothing installed/enabled), ``unsupported`` (language), ``empty``, ``failed`` (engine/network)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class Audio:
    data: bytes
    mime: str
    engine: str


class Engine(Protocol):
    name: str
    def available(self) -> bool: ...
    def synth(self, text: str, lang: str) -> Audio: ...


def _module_present(name: str) -> bool:
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):  # pragma: no cover - broken installs
        return False


class EdgeEngine:
    name = "edge"

    def __init__(self, timeout: float = 15.0) -> None:
        self.timeout = timeout

    def available(self) -> bool:
        return _module_present("edge_tts")

    def synth(self, text: str, lang: str) -> Audio:
        import edge_tts  # type: ignore[import-not-found]

        voice = EDGE_VOICES.get(lang)
        if not voice:
            raise TtsError("unsupported", lang)

        async def run() -> bytes:
            buf = bytearray()
            async for chunk in edge_tts.Communicate(text, voice, rate="-5%").stream():
                if chunk.get("type") == "audio":
                    buf += chunk["data"]
            return bytes(buf)

        try:                                                    # a private thread: the caller may already be inside an event loop (async servers, test runners)
            with ThreadPoolExecutor(max_workers=1) as pool:
                data = pool.submit(lambda: asyncio.run(asyncio.wait_for(run(), self.timeout))).result(self.timeout + 5)
        except Exception as exc:  # noqa: BLE001 - network, auth, timeout: all mean "no audio this time"
            raise TtsError("failed", type(exc).__name__) from exc
        if not data:
            raise TtsError("failed", "empty audio")
        return Audio(data, "audio/mpeg", self.name)


class GttsEngine:
    name = "gtts"

    def available(self) -> bool:
        return _module_present("gtts")

    def synth(self, text: str, lang: str) -> Audio:
        from gtts import gTTS  # type: ignore[import-not-found]

        code = GTTS_LANGS.get(lang)
        if not code:
            raise TtsError("unsupported", lang)
        buf = io.BytesIO()
        try:
            gTTS(text=text, lang=code, tld="co.in" if lang == "en" else "com").write_to_fp(buf)
        except Exception as exc:  # noqa: BLE001
            raise TtsError("failed", type(exc).__name__) from exc
        data = buf.getvalue()
        if not data:
            raise TtsError("failed", "empty audio")
        return Audio(data, "audio/mpeg", self.name)


class MockEngine:
    """A short sine tone whose length follows the text.  ``calls`` records (text, lang) for assertions."""

    name = "mock"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = False

    def available(self) -> bool:
        return True

    def synth(self, text: str, lang: str) -> Audio:
        self.calls.append((text, lang))
        if self.fail:
            raise TtsError("failed", "mock failure")
        sr, secs = 8000, min(2.0, 0.25 + 0.01 * len(text))
        frames = b"".join(struct.pack("<h", int(6000 * math.sin(2 * math.pi * 330 * i / sr))) for i in range(int(sr * secs)))
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(frames)
        return Audio(buf.getvalue(), "audio/wav", self.name)


_MARKUP = re.compile(r"[*_`#>|]+")


def speakable(text: str) -> str:
    """Plain text for a voice: no markdown, URLs or run-on whitespace."""
    text = re.sub(r"https?://\S+", " ", text or "")
    text = _MARKUP.sub(" ", text)
    return " ".join(text.split())


class TtsService:
    """Picks an engine, caches finished clips (the questions repeat across patients) and enforces limits."""

    CACHE_ITEMS = 160

    def __init__(self, cfg: Config, engine: Engine | None = None) -> None:
        self.cfg = cfg
        self.max_chars = cfg.tts_max_chars
        self.engine: Engine | None = engine if engine is not None else self._pick(cfg.tts_engine)
        self._cache: OrderedDict[str, Audio] = OrderedDict()
        self._lock = threading.Lock()
        if self.engine is not None:
            log.info("server TTS engine: %s", self.engine.name)

    @staticmethod
    def _pick(choice: str) -> Engine | None:
        if choice == "off":
            return None
        if choice == "mock":
            return MockEngine()
        candidates: list[Engine] = {"edge": [EdgeEngine()], "gtts": [GttsEngine()]}.get(choice, [EdgeEngine(), GttsEngine()])
        return next((e for e in candidates if e.available()), None)

    def available(self) -> bool:
        return self.engine is not None and self.engine.available()

    def health(self) -> dict[str, Any]:
        return {"engine": self.engine.name if self.engine else None, "available": self.available(),
                "requested": self.cfg.tts_engine}

    def synthesize(self, text: str, lang: str) -> Audio:
        if not self.available():
            raise TtsError("unavailable")
        if not i18n.is_supported(lang):
            raise TtsError("unsupported", lang)
        text = speakable(text)[: self.max_chars]
        if not any(ch.isalnum() for ch in text):
            raise TtsError("empty")
        key = hashlib.sha256(f"{lang}\0{text}".encode()).hexdigest()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
                return hit
        try:
            audio = self.engine.synth(text, lang)          # type: ignore[union-attr]  # available() proved it exists
        except TtsError:
            # If Microsoft Edge TTS is temporarily unreachable, try Google TTS
            # rather than silently dropping voice in Chrome/Edge.
            if self.engine.name != "edge":
                raise
            fallback = GttsEngine()
            if not fallback.available():
                raise
            audio = fallback.synth(text, lang)
        with self._lock:
            self._cache[key] = audio
            while len(self._cache) > self.CACHE_ITEMS:
                self._cache.popitem(last=False)
        return audio
