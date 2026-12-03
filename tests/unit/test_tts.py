"""Server-side text-to-speech: engine choice, caching, limits, and that every supported language has a voice."""
import pytest

from config import Config
from modules import i18n, tts as T


def _cfg(**kw):
    return Config(testing=True, debug=True, tts_engine=kw.pop("tts_engine", "mock"), **kw)


def test_every_supported_language_has_a_voice_for_each_online_engine():
    for code in i18n.supported_codes():
        assert code in T.EDGE_VOICES and code in T.GTTS_LANGS, code
    assert T.EDGE_VOICES["ta"].startswith("ta-IN-") and T.EDGE_VOICES["te"].startswith("te-IN-")


def test_off_means_unavailable():
    svc = T.TtsService(_cfg(tts_engine="off"))
    assert not svc.available() and svc.health()["engine"] is None
    with pytest.raises(T.TtsError) as e:
        svc.synthesize("hello", "en")
    assert e.value.code == "unavailable"


def test_auto_without_packages_is_unavailable_not_an_error(monkeypatch):
    monkeypatch.setattr(T, "_module_present", lambda name: False)
    assert not T.TtsService(_cfg(tts_engine="auto")).available()


def test_auto_prefers_edge_then_gtts(monkeypatch):
    monkeypatch.setattr(T, "_module_present", lambda name: name in ("edge_tts", "gtts"))
    assert T.TtsService(_cfg(tts_engine="auto")).engine.name == "edge"
    monkeypatch.setattr(T, "_module_present", lambda name: name == "gtts")
    assert T.TtsService(_cfg(tts_engine="auto")).engine.name == "gtts"


def test_mock_returns_playable_wav_and_caches_repeats():
    svc = T.TtsService(_cfg())
    a = svc.synthesize("தலைவலி இருக்கிறதா?", "ta")
    b = svc.synthesize("  தலைவலி   இருக்கிறதா? ", "ta")                    # same sentence, different whitespace
    assert a.mime == "audio/wav" and a.data[:4] == b"RIFF" and a is b
    assert len(svc.engine.calls) == 1
    svc.synthesize("தலைவலி இருக்கிறதா?", "hi")                              # another language is another clip
    assert len(svc.engine.calls) == 2


def test_cache_is_bounded():
    svc = T.TtsService(_cfg())
    for i in range(T.TtsService.CACHE_ITEMS + 25):
        svc.synthesize(f"question number {i}", "en")
    assert len(svc._cache) == T.TtsService.CACHE_ITEMS


def test_text_is_cleaned_trimmed_and_checked():
    assert T.speakable("**Fever** see https://x.example/a  now") == "Fever see now"
    svc = T.TtsService(_cfg(tts_max_chars=20))
    svc.synthesize("a" * 100, "en")
    assert len(svc.engine.calls[0][0]) == 20
    for junk in ("", "   ", "***", "..."):
        with pytest.raises(T.TtsError) as e:
            svc.synthesize(junk, "en")
        assert e.value.code == "empty"


def test_unsupported_language_is_refused():
    with pytest.raises(T.TtsError) as e:
        T.TtsService(_cfg()).synthesize("hello", "xx")
    assert e.value.code == "unsupported"


def test_engine_failure_is_a_tts_error_and_is_not_cached():
    svc = T.TtsService(_cfg())
    svc.engine.fail = True
    with pytest.raises(T.TtsError) as e:
        svc.synthesize("hello", "en")
    assert e.value.code == "failed"
    svc.engine.fail = False
    assert svc.synthesize("hello", "en").data


def test_config_validation():
    from config import ConfigError
    with pytest.raises(ConfigError):
        Config(testing=True, tts_engine="siri").validate()
    with pytest.raises(ConfigError):
        Config(tts_engine="mock", secret_key="x", encryption_key="y").validate()
    assert Config.from_env({"TTS_ENGINE": " GTTS "}, load_env_file=False).tts_engine == "gtts"


# ---------------------------------------------------------------------------
# The real engines, against stand-ins for the vendor packages (neither could be installed where this was built)
# ---------------------------------------------------------------------------
def _fake_edge(monkeypatch, chunks=None, error=None):
    import sys
    import types

    seen = {}

    class Communicate:
        def __init__(self, text, voice, rate=None):
            seen.update(text=text, voice=voice, rate=rate)

        async def stream(self):
            if error:
                raise error
            for c in chunks if chunks is not None else [{"type": "WordBoundary"}, {"type": "audio", "data": b"ID3one"}, {"type": "audio", "data": b"two"}]:
                yield c

    mod = types.ModuleType("edge_tts")
    mod.Communicate = Communicate
    monkeypatch.setitem(sys.modules, "edge_tts", mod)
    return seen


def test_edge_engine_collects_audio_chunks_and_uses_the_language_voice(monkeypatch):
    seen = _fake_edge(monkeypatch)
    a = T.EdgeEngine().synth("காய்ச்சல் இருக்கிறதா?", "ta")
    assert a.data == b"ID3onetwo" and a.mime == "audio/mpeg" and a.engine == "edge"
    assert seen["voice"] == "ta-IN-PallaviNeural" and seen["text"].startswith("காய்ச்சல்")


def test_edge_engine_errors_become_tts_errors(monkeypatch):
    _fake_edge(monkeypatch, error=ConnectionError("offline"))
    with pytest.raises(T.TtsError) as e:
        T.EdgeEngine().synth("hello", "en")
    assert e.value.code == "failed" and "offline" not in str(e.value)                  # the reason class only, never details that could echo the text
    _fake_edge(monkeypatch, chunks=[{"type": "WordBoundary"}])                           # no audio at all
    with pytest.raises(T.TtsError):
        T.EdgeEngine().synth("hello", "en")
    with pytest.raises(T.TtsError) as e:
        T.EdgeEngine().synth("hello", "xx")
    assert e.value.code == "unsupported"


def test_edge_engine_times_out(monkeypatch):
    import asyncio
    import sys
    import types

    class Slow:
        def __init__(self, *a, **k): pass

        async def stream(self):
            await asyncio.sleep(5)
            yield {"type": "audio", "data": b"x"}

    mod = types.ModuleType("edge_tts")
    mod.Communicate = Slow
    monkeypatch.setitem(sys.modules, "edge_tts", mod)
    with pytest.raises(T.TtsError) as e:
        T.EdgeEngine(timeout=0.05).synth("hello", "en")
    assert e.value.code == "failed"


def test_gtts_engine(monkeypatch):
    import sys
    import types

    seen = {}

    class gTTS:
        def __init__(self, text, lang, tld="com"):
            seen.update(text=text, lang=lang, tld=tld)

        def write_to_fp(self, fp):
            fp.write(b"MP3DATA")

    mod = types.ModuleType("gtts")
    mod.gTTS = gTTS
    monkeypatch.setitem(sys.modules, "gtts", mod)
    a = T.GttsEngine().synth("జ్వరం ఉందా?", "te")
    assert a.data == b"MP3DATA" and seen["lang"] == "te" and seen["tld"] == "com"
    T.GttsEngine().synth("Do you have a fever?", "en")
    assert seen["tld"] == "co.in"
    with pytest.raises(T.TtsError):
        T.GttsEngine().synth("x", "xx")

    class Broken(gTTS):
        def write_to_fp(self, fp):
            raise OSError("no network")

    mod.gTTS = Broken
    with pytest.raises(T.TtsError) as e:
        T.GttsEngine().synth("hello", "en")
    assert e.value.code == "failed"


def test_module_presence_check():
    assert T._module_present("json") and not T._module_present("definitely_not_installed_pkg_xyz")
