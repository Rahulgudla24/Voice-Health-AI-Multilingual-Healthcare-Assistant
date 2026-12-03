"""ASR: preprocessing, engine orchestration (fake Whisper), language retries, confidence, correction."""
from types import SimpleNamespace

import numpy as np
import pytest

from modules import asr
from modules.asr import AsrError, AsrService, MockEngine, RawResult, WhisperEngine


# ---- preprocessing ----------------------------------------------------------------------------
def test_preprocess_accepts_speechlike_wav(cfg, audio):
    samples, info = asr.preprocess_audio(audio.wav(2.0), cfg)
    assert samples.dtype == np.float32 and info.speech_seconds > 1.0 and 1.9 < info.raw_seconds < 2.1
    assert np.max(np.abs(samples)) == pytest.approx(0.9, abs=0.02)             # peak-normalised


def test_silence_around_speech_is_trimmed(cfg, audio):
    samples, info = asr.preprocess_audio(audio.wav(1.5, lead=2.0, tail=2.0), cfg)
    assert samples.size / asr.SAMPLE_RATE < 2.5 and info.raw_seconds >= 5.5


@pytest.mark.parametrize("fmt", ["webm", "ogg", "mp3", "m4a"])
def test_browser_container_formats_decode(cfg, audio, fmt):
    samples, info = asr.preprocess_audio(audio.encode(audio.wav(2.0), fmt), cfg)
    assert info.speech_seconds > 1.0


def test_too_short_too_long_silent_unreadable(cfg, audio):
    with pytest.raises(AsrError) as e:
        asr.preprocess_audio(audio.wav(0.2), cfg)
    assert e.value.code == "too_short"
    with pytest.raises(AsrError) as e:
        asr.preprocess_audio(audio.wav(5.0), cfg.with_overrides({"max_audio_seconds": 3.0}))
    assert e.value.code == "too_long"
    with pytest.raises(AsrError) as e:
        asr.preprocess_audio(audio.wav(2.0, "silence"), cfg)
    assert e.value.code == "silent"
    for junk in (b"", b"not audio at all" * 100):
        with pytest.raises(AsrError) as e:
            asr.preprocess_audio(junk, cfg)
        assert e.value.code == "audio_unreadable"


def test_oversized_upload_rejected_before_decoding(cfg):
    with pytest.raises(AsrError) as e:
        asr.preprocess_audio(b"\0" * (cfg.max_audio_mb * 1024 * 1024 + 1), cfg)
    assert e.value.code == "too_large"


# ---- fake faster-whisper -----------------------------------------------------------------------
def seg(text, lp=-0.15, nsp=0.02, start=0.0, end=2.0):
    return SimpleNamespace(text=text, avg_logprob=lp, no_speech_prob=nsp, start=start, end=end)


class FakeModel:
    instances = 0

    def __init__(self, *a, **k):
        FakeModel.instances += 1
        self.calls = []
        self.script = {}                      # language -> (segments, probability)
        self.auto = ([seg("hello")], "en", 0.9, [("en", 0.9)])

    def transcribe(self, audio, language=None, initial_prompt=None, **kw):
        self.calls.append(dict(language=language, prompt=initial_prompt, kw=kw))
        if language and language in self.script:
            segs, prob = self.script[language]
            return iter(segs), SimpleNamespace(language=language, language_probability=1.0, all_language_probs=None)
        segs, lang, prob, cands = self.auto
        return iter(segs), SimpleNamespace(language=lang, language_probability=prob, all_language_probs=cands)


@pytest.fixture()
def fake_whisper(cfg):
    FakeModel.instances = 0
    model_holder = {}

    def factory(*a, **k):
        m = FakeModel()
        model_holder["m"] = m
        return m

    engine = WhisperEngine(cfg, model_factory=factory)
    return engine, model_holder


def test_model_loaded_once_and_whisper_settings_applied(cfg, audio, fake_whisper):
    engine, holder = fake_whisper
    svc = AsrService(cfg, engine=engine)
    svc.transcribe(audio.wav(2.0))
    svc.transcribe(audio.wav(2.0))
    assert FakeModel.instances == 1
    kw = holder["m"].calls[0]["kw"]
    assert kw["beam_size"] == 5 and kw["vad_filter"] is True and kw["condition_on_previous_text"] is False
    assert len(kw["temperature"]) > 1 and "min_silence_duration_ms" in kw["vad_parameters"]


def test_model_load_failure_degrades_and_is_not_retried_immediately(cfg, audio):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise OSError("offline")

    svc = AsrService(cfg, engine=WhisperEngine(cfg, model_factory=boom))
    with pytest.raises(AsrError) as e:
        svc.transcribe(audio.wav(2.0))
    assert e.value.code == "engine_unavailable"
    assert not svc.primary.available()                       # cooling down, no repeated slow downloads
    with pytest.raises(AsrError):
        svc.transcribe(audio.wav(2.0))
    assert len(calls) == 2                                   # "auto" device: one try, one cpu fallback; never retried while cooling down


def test_confident_detection_needs_one_pass(cfg, audio, fake_whisper):
    engine, holder = fake_whisper
    svc = AsrService(cfg, engine=engine)
    engine._load()
    holder["m"].auto = ([seg("எனக்கு தலைவலி இருக்கு")], "ta", 0.97, [("ta", 0.97), ("ml", 0.02)])
    t = svc.transcribe(audio.wav(2.0))
    assert t.language == "ta" and t.attempts == 1 and not t.needs_confirmation and t.confidence > 0.7
    assert holder["m"].calls[0]["language"] is None and holder["m"].calls[0]["prompt"] is None


def test_low_language_probability_triggers_retry_with_supported_candidate(cfg, audio, fake_whisper):
    engine, holder = fake_whisper
    svc = AsrService(cfg, engine=engine)
    engine._load()
    m = holder["m"]
    m.auto = ([seg("hmm", lp=-1.2)], "ur", 0.35, [("ur", 0.35), ("hi", 0.33), ("en", 0.1)])     # Urdu guess is unsupported
    m.script["hi"] = ([seg("मुझे दो दिन से बुखार है", lp=-0.1)], 1.0)
    t = svc.transcribe(audio.wav(2.0))
    assert t.language == "hi" and t.attempts == 2
    assert [c["language"] for c in m.calls] == [None, "hi"]
    assert m.calls[1]["prompt"] and "बुखार" in m.calls[1]["prompt"]          # language-specific medical prompt


def test_empty_result_retries_session_language_first(cfg, audio, fake_whisper):
    engine, holder = fake_whisper
    svc = AsrService(cfg, engine=engine)
    engine._load()
    m = holder["m"]
    m.auto = ([], "en", 0.4, [("en", 0.4), ("te", 0.3)])
    m.script["te"] = ([seg("నాకు జ్వరం ఉంది")], 1.0)
    t = svc.transcribe(audio.wav(2.0), session_lang="te")
    assert t.language == "te" and "te" in [c["language"] for c in m.calls]


def test_locked_language_is_forced_without_retries(cfg, audio, fake_whisper):
    engine, holder = fake_whisper
    svc = AsrService(cfg, engine=engine)
    engine._load()
    holder["m"].script["ml"] = ([seg("പനി ഉണ്ട്", lp=-0.9)], 1.0)
    t = svc.transcribe(audio.wav(2.0), session_lang="ml", locked=True)
    assert t.attempts == 1 and holder["m"].calls[0]["language"] == "ml" and t.language == "ml"


def test_low_confidence_requires_confirmation(cfg, audio, fake_whisper):
    engine, holder = fake_whisper
    svc = AsrService(cfg, engine=engine)
    engine._load()
    holder["m"].auto = ([seg("fever maybe", lp=-1.6, nsp=0.4)], "en", 0.95, [("en", 0.95)])
    t = svc.transcribe(audio.wav(2.0))
    assert t.confidence < cfg.asr_confidence_threshold and t.needs_confirmation


def test_wrong_script_output_is_flagged(cfg, audio, fake_whisper):
    engine, holder = fake_whisper
    svc = AsrService(cfg, engine=engine)
    engine._load()
    holder["m"].script["ta"] = ([seg("mujhe bukhar hai")], 1.0)           # Tamil forced, Latin text came back
    t = svc.transcribe(audio.wav(2.0), session_lang="ta", locked=True)
    assert t.needs_confirmation


def test_text_script_overrides_engine_language_guess(cfg, audio, fake_whisper):
    engine, holder = fake_whisper
    svc = AsrService(cfg, engine=engine)
    engine._load()
    holder["m"].auto = ([seg("எனக்கு காய்ச்சல்")], "en", 0.9, [("en", 0.9)])      # engine says English, text is Tamil
    assert svc.transcribe(audio.wav(2.0)).language == "ta"


def test_nothing_recognised_is_an_error(cfg, audio, fake_whisper):
    engine, holder = fake_whisper
    svc = AsrService(cfg, engine=engine)
    engine._load()
    holder["m"].auto = ([], "en", 0.9, [("en", 0.9)])
    with pytest.raises(AsrError) as e:
        svc.transcribe(audio.wav(2.0))
    assert e.value.code == "empty_transcript"


# ---- mock + secondary engines ----------------------------------------------------------------------
def test_mock_engine_queue(cfg, audio):
    svc = AsrService(cfg)
    assert isinstance(svc.mock, MockEngine)
    svc.mock.queue("fever and headache", "en")
    t = svc.transcribe(audio.wav(1.5))
    assert t.text == "fever and headache" and t.engine == "mock" and svc.available()


def test_secondary_engine_used_when_primary_unavailable(cfg, audio):
    class Down:
        name = "whisper"

        def available(self):
            return False

    class Fake:
        enabled = True

        def transcribe_audio(self, wav, lang):
            return {"text": "எனக்கு தலைவலி", "language": "ta"}

    svc = AsrService(cfg.with_overrides({"gemini_audio_stt": True}), llm=Fake(), engine=Down())
    t = svc.transcribe(audio.wav(1.5))
    assert t.engine == "gemini" and t.language == "ta"


def test_no_engine_available(cfg, audio):
    class Down:
        name = "whisper"

        def available(self):
            return False

    with pytest.raises(AsrError) as e:
        AsrService(cfg, engine=Down()).transcribe(audio.wav(1.5))
    assert e.value.code == "engine_unavailable"


def test_health_reports_components(cfg):
    h = AsrService(cfg).health()
    assert h["ffmpeg"] and h["engine"] == "mock"


# ---- fuzzy correction -----------------------------------------------------------------------------
def test_fuzzy_correction_fixes_near_misses_and_logs_them():
    fixed, fixes = asr.correct_transcript("I have a hedache and diarhea", "en")
    assert "headache" in fixed and "diarrhea" in fixed and {f.replacement for f in fixes} >= {"headache", "diarrhea"}
    assert all(f.score >= 86 for f in fixes)


def test_fuzzy_correction_is_conservative():
    text = "I went to the weekend market with my family"
    assert asr.correct_transcript(text, "en") == (text, [])
    assert asr.correct_transcript("", "en") == ("", [])
    assert asr.correct_transcript("fever", "en")[1] == []                     # already a dictionary word


def test_fuzzy_correction_works_for_indic_scripts():
    fixed, fixes = asr.correct_transcript("எனக்கு தலைவலீ இருக்கு", "ta")
    assert "தலைவலி" in fixed or not fixes          # either corrected or left alone, never mangled
    assert "எனக்கு" in fixed


# ---- resilience: the things that make "voice could not be recognised" on real machines ------------------------------
def test_gpu_that_cannot_start_falls_back_to_cpu_int8(cfg):
    seen = []

    def factory(model, device, compute_type):
        seen.append((device, compute_type))
        if device != "cpu":
            raise RuntimeError("Library libcublas.so.12 is not found")
        return FakeModel()

    eng = WhisperEngine(cfg.with_overrides({"whisper_device": "auto", "whisper_compute_type": "float16"}), model_factory=factory)
    assert eng._load() is not None
    assert seen == [("auto", "float16"), ("cpu", "int8")] and eng.load_error is None


def test_gpu_failure_at_transcribe_time_is_retried_once_on_cpu(cfg, audio):
    state = {"cpu": False}

    class Flaky(FakeModel):
        def transcribe(self, audio_, language=None, initial_prompt=None, **kw):
            if not state["cpu"]:
                raise RuntimeError("cuDNN failed")
            return super().transcribe(audio_, language, initial_prompt, **kw)

    def factory(model, device, compute_type):
        state["cpu"] = device == "cpu"
        return Flaky()

    svc = AsrService(cfg.with_overrides({"whisper_device": "auto"}), engine=WhisperEngine(cfg.with_overrides({"whisper_device": "auto"}), model_factory=factory))
    t = svc.transcribe(audio.wav(2.0))
    assert t.text and svc.primary._cpu_only


def test_explicit_cpu_failure_is_reported_not_retried_forever(cfg, audio):
    class Broken(FakeModel):
        def transcribe(self, *a, **k):
            raise RuntimeError("boom")

    c = cfg.with_overrides({"whisper_device": "cpu"})
    svc = AsrService(c, engine=WhisperEngine(c, model_factory=lambda *a, **k: Broken()))
    with pytest.raises(AsrError) as e:
        svc.transcribe(audio.wav(2.0))
    assert e.value.code == "engine_failed"


def test_quiet_microphone_vad_empty_result_is_retried_without_vad(cfg, audio):
    class VadShy(FakeModel):
        def transcribe(self, audio_, language=None, initial_prompt=None, **kw):
            self.calls.append(dict(language=language, prompt=initial_prompt, kw=kw))
            if kw.get("vad_filter"):
                return iter([]), SimpleNamespace(language="en", language_probability=0.9, all_language_probs=[("en", 0.9)])
            return iter([seg("I have a fever")]), SimpleNamespace(language="en", language_probability=0.9, all_language_probs=[("en", 0.9)])

    holder = {}
    eng = WhisperEngine(cfg, model_factory=lambda *a, **k: holder.setdefault("m", VadShy()))
    t = AsrService(cfg, engine=eng).transcribe(audio.wav(2.0))
    assert t.text == "I have a fever"
    flags = [c["kw"]["vad_filter"] for c in holder["m"].calls]
    assert flags[:2] == [True, False] and "vad_parameters" not in holder["m"].calls[1]["kw"]


# ---------------------------------------------------------------------------
# Language identification restricted to the supported languages (auto-detect)
# ---------------------------------------------------------------------------
def _svc_with_mock(cfg, langid=True):
    from modules import asr as A
    svc = A.AsrService(cfg.with_overrides({"asr_langid": langid}))
    return svc, svc.mock


def _clip(seconds=4.0):
    from tests.conftest import make_wav
    return make_wav(seconds, lead=0.2, tail=0.2)


def test_detection_is_ranked_over_supported_languages_only(cfg):
    svc, m = _svc_with_mock(cfg)
    m.queue_detection([("ur", 0.50), ("hi", 0.30), ("ta", 0.10), ("bn", 0.10)])      # Whisper thinks Urdu; we do not support Urdu
    m.queue("मुझे बुखार है", "hi", 0.4)
    t = svc.transcribe(_clip())
    assert m.calls[0]["language"] == "hi"                                               # decoded as Hindi from the start, no wasted pass
    assert t.language == "hi"


def test_confident_detection_decodes_once_in_that_language(cfg):
    svc, m = _svc_with_mock(cfg)
    m.queue_detection([("ta", 0.93), ("te", 0.04), ("ml", 0.02)])
    m.queue("எனக்கு காய்ச்சல் இருக்கிறது", "ta", 1.0)
    t = svc.transcribe(_clip())
    assert [c["language"] for c in m.calls] == ["ta"] and t.language == "ta" and t.attempts == 1
    assert 0.9 < t.language_probability <= 1.0                                          # the identification probability, not the forced 1.0


def test_ambiguous_detection_decodes_both_candidates_and_keeps_the_better(cfg):
    from modules import asr as A
    svc, m = _svc_with_mock(cfg)
    m.queue_detection([("te", 0.50), ("kn", 0.45), ("ta", 0.05)])
    m.queue("కరుపు", "te", 1.0, quality=0.3)                                             # poor decode in the top guess
    m.queue("ನನಗೆ ಜ್ವರ ಬಂದಿದೆ", "kn", 1.0, quality=0.9)                                  # fluent decode in the runner-up
    t = svc.transcribe(_clip())
    assert [c["language"] for c in m.calls] == ["te", "kn"]
    assert t.language == "kn" and "ಜ್ವರ" in t.text


def test_short_clip_leans_on_the_conversation_language(cfg):
    svc, m = _svc_with_mock(cfg)
    m.queue_detection([("te", 0.46), ("ta", 0.40), ("ml", 0.14)])                       # "ஆமாம்" is 0.8 s long: nearly a coin toss
    m.queue("ஆமாம்", "ta", 1.0)
    svc.transcribe(_clip(1.0), session_lang="ta")
    assert m.calls[0]["language"] == "ta"                                               # ta x2 outweighs te


def test_long_clip_ignores_the_prior_when_the_audio_is_clear(cfg):
    svc, m = _svc_with_mock(cfg)
    m.queue_detection([("hi", 0.95), ("ta", 0.03)])
    m.queue("मुझे सिरदर्द है", "hi", 1.0)
    t = svc.transcribe(_clip(5.0), session_lang="ta")
    assert t.language == "hi" and m.calls[0]["language"] == "hi"                        # the patient switched language: follow them


def test_detection_failure_falls_back_to_plain_auto(cfg):
    svc, m = _svc_with_mock(cfg)                                                         # the mock has nothing scripted => no identification
    m.queue("I have a fever", "en", 0.95)
    t = svc.transcribe(_clip())
    assert m.calls[0]["language"] is None and t.language == "en"


def test_locked_language_skips_identification(cfg):
    svc, m = _svc_with_mock(cfg)
    m.queue_detection([("hi", 0.99)])
    m.queue("எனக்கு தலைவலி", "ta", 1.0)
    svc.transcribe(_clip(), session_lang="ta", locked=True)
    assert m.detect_calls == 0 and m.calls[0]["language"] == "ta"


def test_separate_language_identification_is_off_by_default(cfg):
    svc, m = _svc_with_mock(cfg, langid=False)
    m.queue_detection([("ta", 0.99)])
    m.queue("எனக்கு காய்ச்சல்", "ta", 0.95)
    t = svc.transcribe(_clip())
    assert m.detect_calls == 0 and m.calls[0]["language"] is None and t.language == "ta"      # Whisper's own detection decides, as in 2.1


def test_short_clip_also_tries_the_conversation_language_when_it_was_nearly_as_likely(cfg):
    from modules import asr as A
    svc, m = _svc_with_mock(cfg, langid=False)
    m.queue("yes", "en", 0.9)
    m._queue[0].candidates = [("en", 0.45), ("ta", 0.40), ("te", 0.1)]
    m.queue("ஆமாம்", "ta", 1.0, quality=0.95)
    t = svc.transcribe(_clip(1.0), session_lang="ta")
    assert [c["language"] for c in m.calls] == [None, "ta"] and t.language == "ta"


def test_long_clip_does_not_second_guess_a_clear_detection(cfg):
    svc, m = _svc_with_mock(cfg, langid=False)
    m.queue("I have a fever and a headache", "en", 0.95, quality=0.9)
    m._queue[0].candidates = [("en", 0.9), ("ta", 0.05)]
    svc.transcribe(_clip(5.0), session_lang="ta")
    assert len(m.calls) == 1
