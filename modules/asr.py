"""Speech-to-text: audio preprocessing, Whisper, confidence, language handling, fuzzy correction.

Pipeline (``AsrService.transcribe``)::

    browser audio (webm/ogg/mp4/wav)
      -> ffmpeg: 16 kHz mono, high-pass          -> reject empty / too short / too long
      -> numpy: trim silence, peak-normalise
      -> engine (faster-whisper | Gemini | mock)  auto-detects language; if the detection is weak
         or the text is empty, re-transcribes with the most plausible supported languages
      -> fuzzy correction against the symptom dictionary (every change is counted)
      -> confidence score  -> low confidence = the UI asks the patient to confirm/edit the text

The Whisper model is loaded lazily, once per process, and a load failure degrades to "voice
unavailable" (typed input keeps working).  User speech / transcripts are never logged.
"""
from __future__ import annotations

import importlib.util
import io
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

import numpy as np

from config import Config
from modules import fuzzy, i18n
from modules import language as L

log = logging.getLogger(__name__)

SAMPLE_RATE = 16_000
SPEECH_FLOOR_DBFS = -48.0          # frames quieter than this (or the noise floor + 10 dB) are "silence"
MIN_SPEECH_SECONDS = 0.30
FFMPEG_TIMEOUT = 40


class AsrError(Exception):
    """Audio cannot be transcribed.  ``code`` maps to a localised ``error_*`` UI string."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


# ---------------------------------------------------------------------------
# Audio preprocessing
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class AudioInfo:
    raw_seconds: float
    speech_seconds: float
    peak_dbfs: float
    rms_dbfs: float


def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


def decode_audio(data: bytes) -> np.ndarray:
    """Decode any container ffmpeg understands to mono float32 @ 16 kHz (-1..1)."""
    exe = ffmpeg_path()
    if not exe:
        raise AsrError("ffmpeg_missing", "ffmpeg is not installed")
    fd, path = tempfile.mkstemp(prefix="vh_", suffix=".bin")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", path, "-vn", "-ac", "1",
               "-ar", str(SAMPLE_RATE), "-af", "highpass=f=80", "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT, check=False)
        except subprocess.TimeoutExpired as exc:
            raise AsrError("audio_unreadable", "ffmpeg timeout") from exc
        if proc.returncode != 0 or not proc.stdout:
            raise AsrError("audio_unreadable", "ffmpeg could not decode the audio")
        return np.frombuffer(proc.stdout, dtype="<i2").astype(np.float32) / 32768.0
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _dbfs(x: float) -> float:
    return 20 * math.log10(max(x, 1e-9))


def trim_and_normalize(samples: np.ndarray, pad_seconds: float = 0.25) -> tuple[np.ndarray, float]:
    """Trim leading/trailing silence (keeping a little padding) and peak-normalise.
    Returns ``(samples, speech_seconds)``; ``speech_seconds`` is 0 for an all-silent clip."""
    if samples.size == 0:
        return samples, 0.0
    frame = int(0.02 * SAMPLE_RATE)
    n = samples.size // frame
    if n == 0:
        return samples, samples.size / SAMPLE_RATE
    rms = np.sqrt(np.mean(samples[: n * frame].reshape(n, frame) ** 2, axis=1) + 1e-12)
    db = 20 * np.log10(rms)
    floor = float(np.percentile(db, 10))
    thresh = max(SPEECH_FLOOR_DBFS, floor + 10.0)
    voiced = np.where(db > thresh)[0]
    if voiced.size == 0:
        return samples[:0], 0.0
    pad = int(pad_seconds / 0.02)
    lo, hi = max(0, voiced[0] - pad), min(n, voiced[-1] + 1 + pad)
    out = samples[lo * frame: hi * frame].copy()
    peak = float(np.max(np.abs(out))) or 1.0
    gain = min(0.9 / peak, 100.0)          # at most +40 dB, so noise is never blown up absurdly
    out *= gain
    return out, voiced.size * 0.02


def to_wav_bytes(samples: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


def preprocess_audio(data: bytes, cfg: Config) -> tuple[np.ndarray, AudioInfo]:
    """Validate, decode, trim and normalise.  Raises :class:`AsrError` for unusable clips."""
    if not data:
        raise AsrError("audio_unreadable", "empty upload")
    if len(data) > cfg.max_audio_mb * 1024 * 1024:
        raise AsrError("too_large", "audio too large")
    raw = decode_audio(data)
    raw_s = raw.size / SAMPLE_RATE
    if raw_s > cfg.max_audio_seconds:
        raise AsrError("too_long", f"{raw_s:.0f}s")
    if raw_s < cfg.min_audio_seconds:
        raise AsrError("too_short", f"{raw_s:.2f}s")
    out, speech_s = trim_and_normalize(raw)
    if speech_s < MIN_SPEECH_SECONDS:
        raise AsrError("silent", "no speech detected")
    return out, AudioInfo(raw_s, speech_s, _dbfs(float(np.max(np.abs(raw)))), _dbfs(float(np.sqrt(np.mean(raw ** 2)))))


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------
@dataclass
class RawResult:
    """What an engine returns for one pass."""

    text: str
    language: str | None                     # engine's language code (Whisper codes)
    language_probability: float = 0.0
    quality: float = 0.0                     # 0..1 from segment log-probs / no-speech probabilities
    candidates: list[tuple[str, float]] = field(default_factory=list)   # (language, probability) best first
    engine: str = ""


class Engine(Protocol):
    name: str

    def available(self) -> bool: ...

    def transcribe(self, samples: np.ndarray, language: str | None, prompt: str | None) -> RawResult: ...

    # Optional: ``detect(samples) -> [(whisper_code, probability), ...]`` -- language identification without decoding.


AMBIGUOUS_LANGUAGE = 0.80       # below this share the runner-up language is decoded as well and the better transcript wins
SHORT_CLIP_SECONDS = 3.0        # "yes" / "two days": too little speech to identify a language, so the conversation's language gets a head start


WHISPER_PARAMS: dict[str, Any] = dict(
    beam_size=5,
    vad_filter=True,
    vad_parameters=dict(threshold=0.35, min_silence_duration_ms=600, speech_pad_ms=250, min_speech_duration_ms=150),
    temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0],      # fall back to sampling when decoding fails
    condition_on_previous_text=False,                 # prevents hallucination loops
    compression_ratio_threshold=2.4,
    no_speech_threshold=0.6,
)


class WhisperEngine:
    """faster-whisper wrapper.  The model is created lazily, once, behind a lock."""

    name = "whisper"

    def __init__(self, cfg: Config, model_factory: Callable[..., Any] | None = None) -> None:
        self.cfg = cfg
        self._factory = model_factory
        self._model: Any = None
        self._lock = threading.Lock()
        self._failed_at = 0.0
        self._cpu_only = False
        self.load_error: str | None = None

    def available(self) -> bool:
        if self._model is not None:
            return True
        if self._factory is None and importlib.util.find_spec("faster_whisper") is None:
            self.load_error = "faster-whisper is not installed"
            return False
        if self._failed_at and time.time() - self._failed_at < 300:      # do not hammer a failing download
            return False
        return True

    def _device(self) -> tuple[str, str]:
        """(device, compute_type).  After a GPU failure everything runs on the CPU with int8."""
        dev, ct = self.cfg.whisper_device, self.cfg.whisper_compute_type
        if self._cpu_only:
            return "cpu", ("int8" if ct in ("float16", "int8_float16", "bfloat16") else ct)
        return dev, ct

    def _load(self) -> Any:
        with self._lock:
            if self._model is not None:
                return self._model
            factory = self._factory
            if factory is None:
                from faster_whisper import WhisperModel  # type: ignore
                factory = WhisperModel
            while True:
                device, compute = self._device()
                try:
                    self._model = factory(self.cfg.whisper_model, device=device, compute_type=compute)
                    self.load_error = None
                    log.info("whisper model loaded (%s, %s, %s)", self.cfg.whisper_model, device, compute)
                    return self._model
                except Exception as exc:  # noqa: BLE001
                    if device != "cpu":                                     # e.g. "auto" picked a GPU without CUDA/cuDNN: use the CPU
                        log.warning("whisper could not start on %s (%s: %s); falling back to cpu", device, type(exc).__name__, str(exc)[:200])
                        self._cpu_only = True
                        continue
                    self._failed_at = time.time()
                    self.load_error = type(exc).__name__
                    log.warning("whisper model could not be loaded: %s: %s", type(exc).__name__, str(exc)[:200])
                    raise AsrError("engine_unavailable", "whisper model unavailable") from exc

    @staticmethod
    def _decode(model: Any, samples: np.ndarray, language: str | None, prompt: str | None, vad: bool) -> tuple[list[Any], Any]:
        params = dict(WHISPER_PARAMS)
        params["vad_filter"] = vad
        if not vad:
            params.pop("vad_parameters", None)
        segments, info = model.transcribe(samples.astype(np.float32), language=language, initial_prompt=prompt or None, **params)
        return list(segments), info

    def _decode_resilient(self, samples: np.ndarray, language: str | None, prompt: str | None) -> tuple[list[Any], Any]:
        """Decode with VAD; if that finds no speech (quiet microphones!) once more without VAD; if the GPU misbehaves, once on the CPU."""
        model = self._load()
        try:
            try:
                segs, info = self._decode(model, samples, language, prompt, vad=True)
                if not any((getattr(x, "text", "") or "").strip() for x in segs):
                    segs, info = self._decode(model, samples, language, prompt, vad=False)
                return segs, info
            except Exception as exc:  # noqa: BLE001
                if self._cpu_only or self.cfg.whisper_device == "cpu":
                    raise
                log.warning("whisper failed on the accelerator (%s: %s); retrying on cpu", type(exc).__name__, str(exc)[:200])
                with self._lock:
                    self._cpu_only, self._model = True, None
                model = self._load()
                return self._decode(model, samples, language, prompt, vad=True)
        except AsrError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("whisper transcription failed: %s: %s", type(exc).__name__, str(exc)[:200])
            raise AsrError("engine_failed", "whisper failed") from exc

    def detect(self, samples: np.ndarray) -> list[tuple[str, float]]:
        """Language probabilities for the clip (all 99 Whisper languages, best first); ``[]`` if this faster-whisper cannot do it."""
        model = self._load()
        detect = getattr(model, "detect_language", None)
        if detect is None:
            return []
        try:
            out = detect(samples.astype(np.float32))
            probs = out[2] if isinstance(out, tuple) and len(out) >= 3 else []
            return sorted(((str(l), float(p)) for l, p in probs), key=lambda x: -x[1])
        except Exception as exc:  # noqa: BLE001 - detection is an optimisation; decoding still works without it
            log.info("whisper language detection unavailable: %s", type(exc).__name__)
            return []

    def transcribe(self, samples: np.ndarray, language: str | None, prompt: str | None) -> RawResult:
        segs, info = self._decode_resilient(samples, language, prompt)
        text = " ".join((getattr(s, "text", "") or "").strip() for s in segs).strip()
        total = sum(max(0.01, getattr(s, "end", 0) - getattr(s, "start", 0)) for s in segs) or 1.0
        lp = sum(math.exp(min(0.0, getattr(s, "avg_logprob", -1.0))) * max(0.01, s.end - s.start) for s in segs) / total if segs else 0.0
        nsp = sum(getattr(s, "no_speech_prob", 0.0) * max(0.01, s.end - s.start) for s in segs) / total if segs else 1.0
        quality = max(0.0, min(1.0, lp * (1.0 - 0.5 * nsp)))
        cands = [(l, float(p)) for l, p in (getattr(info, "all_language_probs", None) or [])]
        cands.sort(key=lambda x: -x[1])
        return RawResult(text, getattr(info, "language", language), float(getattr(info, "language_probability", 1.0 if language else 0.0)),
                         quality, cands, self.name)


class MockEngine:
    """Deterministic engine for tests/offline demos (refused in production by ``Config.validate``).
    Queue the transcripts to return; with an empty queue it returns ``default`` (or empty text)."""

    name = "mock"

    def __init__(self, default: RawResult | None = None) -> None:
        self._queue: list[RawResult] = []
        self.default = default
        self.calls: list[dict[str, Any]] = []
        self.detections: list[list[tuple[str, float]]] = []      # scripted language-ID results; empty = "cannot detect"
        self.detect_calls = 0

    def available(self) -> bool:
        return True

    def queue_detection(self, probs: list[tuple[str, float]]) -> None:
        self.detections.append(probs)

    def detect(self, samples: np.ndarray) -> list[tuple[str, float]]:
        self.detect_calls += 1
        return self.detections.pop(0) if self.detections else []

    def queue(self, text: str, language: str = "en", language_probability: float = 0.95, quality: float = 0.9) -> None:
        self._queue.append(RawResult(text, language, language_probability, quality, [(language, language_probability)], self.name))

    def transcribe(self, samples: np.ndarray, language: str | None, prompt: str | None) -> RawResult:
        self.calls.append({"language": language, "prompt": prompt, "samples": int(samples.size)})
        if self._queue:
            return self._queue.pop(0)
        return self.default or RawResult("", language, 0.0, 0.0, [], self.name)


class GeminiEngine:
    """Optional cloud STT (secondary).  Needs ``GEMINI_API_KEY`` and ``GEMINI_AUDIO_STT=true``."""

    name = "gemini"

    def __init__(self, llm: Any) -> None:
        self.llm = llm

    def available(self) -> bool:
        return bool(self.llm is not None and getattr(self.llm, "enabled", False))

    def transcribe(self, samples: np.ndarray, language: str | None, prompt: str | None) -> RawResult:
        try:
            out = self.llm.transcribe_audio(to_wav_bytes(samples), language)
        except Exception as exc:  # noqa: BLE001
            raise AsrError("engine_failed", "gemini stt failed") from exc
        text = (out or {}).get("text", "").strip()
        lang = (out or {}).get("language") or language
        return RawResult(text, lang, 0.8 if text else 0.0, 0.7 if text else 0.0, [(lang, 0.8)] if lang else [], self.name)


# ---------------------------------------------------------------------------
# Fuzzy correction against the symptom dictionary
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Correction:
    original: str
    replacement: str
    score: float


def _vocabulary(code: str) -> dict[str, str]:
    """word -> word for every symptom word of ``code`` (≥4 chars; Latin words for English)."""
    lang = i18n.get_language(code)
    vocab: dict[str, str] = {}
    for entry in lang.data["symptoms"].values():
        for phrase in [entry["display"], *entry["variants"]]:
            for w in L.words(phrase):
                if len(w) >= 4 and not w.isdigit():
                    vocab[w] = w
    return vocab


_vocab_cache: dict[str, dict[str, str]] = {}


def correct_transcript(text: str, code: str, threshold: float = 86.0) -> tuple[str, list[Correction]]:
    """Fix near-miss spellings of symptom words ("hedache" -> "headache").  Conservative: the word
    must be ≥5 chars, share its first letter, not already be a known word, and score ≥ ``threshold``.
    Returns the corrected text and the list of corrections (callers log only the count)."""
    if not text:
        return text, []
    vocab = _vocab_cache.setdefault(code, _vocabulary(code))
    if not vocab:
        return text, []
    words = text.split(" ")
    fixes: list[Correction] = []
    out: list[str] = []
    for w in words:
        core = w.strip(".,;:!?()\"'")
        norm = L.normalize_text(core)
        if len(norm) < 5 or norm in vocab or any(ch.isdigit() for ch in norm):
            out.append(w)
            continue
        best, best_score = None, 0.0
        for cand in vocab:
            if cand[0] != norm[0] or abs(len(cand) - len(norm)) > 2:
                continue
            score = fuzzy.ratio(norm, cand)
            if score > best_score:
                best, best_score = cand, score
        if best and best_score >= threshold and best != norm:
            fixes.append(Correction(core, best, round(best_score, 1)))
            out.append(w.replace(core, best))
        else:
            out.append(w)
    return " ".join(out), fixes


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------
@dataclass
class Transcript:
    """Final transcription result handed to the dialogue layer."""

    text: str
    language: str | None                     # supported app language code (None = unknown)
    language_probability: float
    confidence: float                        # 0..1 overall
    engine: str
    needs_confirmation: bool
    corrections: list[Correction] = field(default_factory=list)
    attempts: int = 1
    audio: AudioInfo | None = None
    romanized: bool = False

    def to_public(self) -> dict[str, Any]:
        return {"text": self.text, "language": self.language, "language_probability": round(self.language_probability, 2),
                "confidence": round(self.confidence, 2), "engine": self.engine, "needs_confirmation": self.needs_confirmation,
                "corrections": len(self.corrections), "attempts": self.attempts}


def _whisper_to_app(code: str | None) -> str | None:
    """Map a Whisper language code to a supported app language code."""
    if not code:
        return None
    for app_code, lang in i18n.load_languages().items():
        if lang.whisper == code or app_code == code:
            return app_code
    return None


def _prompt_for(code: str) -> str | None:
    return i18n.get_language(code).data.get("asr_prompt") or None


class AsrService:
    """Orchestrates preprocessing, engines, retries, correction and confidence."""

    def __init__(self, cfg: Config, llm: Any = None, engine: Engine | None = None, secondary: Engine | None = None) -> None:
        self.cfg = cfg
        self.mock: MockEngine | None = None
        if engine is None:
            if cfg.asr_engine == "mock":
                self.mock = MockEngine()
                engine = self.mock
            else:
                engine = WhisperEngine(cfg)
        self.primary: Engine = engine
        if secondary is None and cfg.gemini_audio_stt and llm is not None:
            secondary = GeminiEngine(llm)
        self.secondary = secondary

    # -- health ---------------------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        info = {"ffmpeg": ffmpeg_path() is not None, "engine": self.primary.name, "primary_available": self.primary.available(),
                "secondary": self.secondary.name if self.secondary else None}
        if isinstance(self.primary, WhisperEngine):
            info.update(model=self.cfg.whisper_model, loaded=self.primary._model is not None, error=self.primary.load_error)
        return info

    def available(self) -> bool:
        return ffmpeg_path() is not None and (self.primary.available() or bool(self.secondary and self.secondary.available()))

    # -- scoring --------------------------------------------------------------------------
    def _score(self, raw: RawResult, app_lang: str | None) -> tuple[float, bool]:
        """(confidence, script_ok) for one pass."""
        text = raw.text.strip()
        if not text:
            return 0.0, False
        script_ok = True
        if app_lang:
            script_ok = L.in_script(text, app_lang, min_ratio=0.5)       # Latin text for a Tamil request = suspicious
        conf = raw.quality
        if len(L.words(text)) < 2:
            conf *= 0.8
        if not script_ok:
            conf *= 0.6
        if app_lang is None:
            conf *= 0.7
        elif raw.language_probability and raw.language_probability < self.cfg.language_confidence_min:
            conf *= 0.85
        return max(0.0, min(1.0, conf)), script_ok

    def _run(self, engine: Engine, samples: np.ndarray, lang_whisper: str | None, prompt: str | None) -> RawResult:
        return engine.transcribe(samples, lang_whisper, prompt)

    # -- language identification ------------------------------------------------------------
    def _ranked_languages(self, engine: Engine, samples: np.ndarray, session_lang: str | None) -> list[tuple[str, float]]:
        """Supported languages ranked by share of the engine's language probabilities (renormalised over the supported set).

        Whisper knows ~99 languages; the patient speaks one of ours.  Ranking only ours stops Hindi becoming Urdu and Telugu
        becoming Kannada-or-Malayalam by accident.  For very short clips the conversation's language gets a head start."""
        detect = getattr(engine, "detect", None)
        if detect is None or not self.cfg.asr_langid:
            return []
        try:
            raw = detect(samples)
        except AsrError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.info("language identification failed: %s", type(exc).__name__)
            return []
        mass: dict[str, float] = {}
        for code, prob in raw or []:
            app = _whisper_to_app(code)
            if app:
                mass[app] = mass.get(app, 0.0) + max(0.0, float(prob))
        if not mass or sum(mass.values()) <= 0:
            return []
        if session_lang in mass and samples.size / SAMPLE_RATE < SHORT_CLIP_SECONDS:
            mass[session_lang] *= 2.0
        total = sum(mass.values())
        return sorted(((a, p / total) for a, p in mass.items()), key=lambda x: -x[1])

    # -- main entry -----------------------------------------------------------------------
    def transcribe(self, audio: bytes, session_lang: str | None = None, locked: bool = False) -> Transcript:
        """Transcribe ``audio``.  ``session_lang`` is the conversation language so far (a prior for
        short clips and for retries); with ``locked`` the patient forced that language, so it is used directly."""
        samples, info = preprocess_audio(audio, self.cfg)
        engines = [e for e in (self.primary, self.secondary) if e is not None and e.available()]
        if not engines:
            raise AsrError("engine_unavailable", "no speech engine available")
        best: tuple[float, RawResult, str | None, bool] | None = None
        attempts = 0
        last_error: AsrError | None = None
        for engine in engines:
            tried: set[str | None] = set()
            ranked: list[tuple[str, float]] = [] if (locked and session_lang) else self._ranked_languages(engine, samples, session_lang)
            share = dict(ranked)
            if locked and session_lang:
                plan: list[str | None] = [session_lang]
            elif ranked:
                plan = [ranked[0][0]] + ([ranked[1][0]] if ranked[0][1] < AMBIGUOUS_LANGUAGE and len(ranked) > 1 else [])
            else:
                plan = [None]
            must_try = {c for c in plan if c}                 # an ambiguous clip is decoded in both candidate languages
            while plan and attempts < 4:
                want = plan.pop(0)
                if want in tried:
                    continue
                tried.add(want)
                whisper_code = i18n.get_language(want).whisper if want else None
                try:
                    raw = self._run(engine, samples, whisper_code, _prompt_for(want) if want else None)
                except AsrError as exc:
                    last_error = exc
                    break
                attempts += 1
                if want and want in share:
                    raw.language_probability = share[want]    # a forced decode reports 1.0; the identification step knows better
                app_lang = want or _whisper_to_app(raw.language)
                if app_lang is None and raw.text:
                    app_lang = L.detect_text_language(raw.text).code
                conf, script_ok = self._score(raw, app_lang)
                if best is None or conf > best[0]:
                    best = (conf, raw, app_lang, script_ok)
                weak = (not raw.text.strip()) or conf < self.cfg.asr_confidence_threshold or \
                    (want is None and (raw.language_probability < self.cfg.language_confidence_min or _whisper_to_app(raw.language) is None))
                if locked or (not weak and not (must_try - tried)):
                    plan.clear()                              # good enough: stop retrying
                elif want is None:
                    supported = [c for l, _ in raw.candidates if (c := _whisper_to_app(l))]
                    retry = ([session_lang] if session_lang else []) + supported[:2]
                    plan += [c for c in retry if c and c not in tried]
                if want is None and not locked and session_lang and app_lang != session_lang and session_lang not in tried \
                        and session_lang not in plan and samples.size / SAMPLE_RATE < SHORT_CLIP_SECONDS:
                    cand = {}                                    # "yes" / "two days": if the conversation's language was nearly as likely, try it too; the better transcript wins
                    for l, pr in raw.candidates:
                        a = _whisper_to_app(l)
                        if a:
                            cand[a] = cand.get(a, 0.0) + pr
                    if cand.get(session_lang, 0.0) >= 0.5 * cand.get(app_lang or "", 0.0):
                        plan.append(session_lang)
                elif weak and not plan:
                    plan += [c for c in ([session_lang] if session_lang else []) + [a for a, _ in ranked] if c and c not in tried][:1]
            if best and best[0] >= self.cfg.asr_confidence_threshold:
                break
        if best is None:
            raise last_error or AsrError("audio_unreadable", "no transcription produced")
        conf, raw, app_lang, script_ok = best
        text = " ".join(raw.text.split())
        if not text:
            raise AsrError("empty_transcript", "nothing recognised")
        corrections: list[Correction] = []
        if app_lang:
            text, corrections = correct_transcript(text, app_lang)
        det = L.detect_text_language(text)
        final_lang = app_lang
        if det.code and det.confidence >= L.SWITCH_MIN_CONFIDENCE and det.source in ("script", "romanized"):
            final_lang = det.code                          # what was actually written beats the engine's guess
        elif final_lang is None:
            final_lang = det.code
        if corrections:
            log.info("asr corrections applied: %d", len(corrections))
        return Transcript(
            text=text, language=final_lang, language_probability=raw.language_probability, confidence=conf,
            engine=raw.engine or engine.name, needs_confirmation=conf < self.cfg.asr_confidence_threshold or not script_ok,
            corrections=corrections, attempts=attempts, audio=info, romanized=det.romanized,
        )
