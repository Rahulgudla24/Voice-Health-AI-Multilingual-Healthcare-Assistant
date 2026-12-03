"""Language detection (script ranges, romanized, code-mixed) and session-level switching."""
import pytest

from modules import language as L

NATIVE = {
    "en": "I have fever and headache for two days",
    "ta": "எனக்கு இரண்டு நாட்களாக காய்ச்சல் மற்றும் தலைவலி உள்ளது",
    "te": "నాకు రెండు రోజులుగా జ్వరం మరియు తలనొప్పి ఉంది",
    "hi": "मुझे दो दिन से बुखार और सिरदर्द है",
    "kn": "ನನಗೆ ಎರಡು ದಿನಗಳಿಂದ ಜ್ವರ ಮತ್ತು ತಲೆನೋವು ಇದೆ",
    "ml": "എനിക്ക് രണ്ട് ദിവസമായി പനിയും തലവേദനയും ഉണ്ട്",
}
ROMAN = {
    "ta": "enakku rendu naalaa kaaichal irukku thalaivali romba",
    "hi": "mujhe do din se bukhar hai aur sar dard bahut",
    "te": "naaku rendu rojulu nunchi jwaram undi thalanoppi",
    "kn": "nanage eradu dinagalinda jwara ide tale novu tumba",
    "ml": "enikku randu divasamayi pani undu thalavedana valare",
}


@pytest.mark.parametrize("code,text", NATIVE.items())
def test_native_script_detected(code, text):
    d = L.detect_text_language(text)
    assert d.code == code and d.confidence >= 0.9 and not d.romanized


@pytest.mark.parametrize("code,text", ROMAN.items())
def test_romanized_detected_and_flagged(code, text):
    d = L.detect_text_language(text)
    assert d.code == code and d.romanized and d.confidence >= L.INIT_MIN_CONFIDENCE


def test_code_mixed_tanglish_prefers_the_indic_language():
    d = L.detect_text_language("I have kaaichal since two days and romba thalaivali")
    assert d.code == "ta" and d.mixed


def test_empty_and_numeric_text_is_undetected():
    for t in ("", "   ", "102 38.5", None):
        assert L.detect_text_language(t).code is None


def test_llm_fallback_only_used_when_rules_are_unsure():
    calls = []

    def fake(text):
        calls.append(text)
        return ("hi", True)

    L.detect_text_language(NATIVE["ta"], llm_detect=fake)
    assert not calls                                   # script evidence is decisive
    d = L.detect_text_language("zzz qqq www", llm_detect=fake)
    assert calls and d.code == "hi" and d.source == "llm"


def test_llm_fallback_errors_are_swallowed():
    def boom(text):
        raise RuntimeError("down")

    assert L.detect_text_language("zzz qqq www", llm_detect=boom).code is None


def test_script_helpers():
    assert L.script_of("த") == "Tamil" and L.script_of("a") == "Latin"
    assert L.in_script("காய்ச்சல்", "ta") and not L.in_script("fever", "ta")
    assert L.script_ratio("abc", "ta") == 0.0


# ---- resolve_language: persistence + switching ---------------------------------------------
def D(code, conf, rom=False):
    return L.Detection(code=code, confidence=conf, source="t", romanized=rom, mixed=False)


def test_first_confident_detection_sets_language():
    assert L.resolve_language(None, False, False, D("ta", 0.98)) == ("ta", False, False)


def test_weak_first_detection_still_better_than_nothing_but_not_below_040():
    assert L.resolve_language(None, False, False, D("ta", 0.5))[0] == "ta"
    assert L.resolve_language(None, False, False, D("ta", 0.2))[0] == "en"


def test_language_persists_on_undetectable_input():
    assert L.resolve_language("ta", False, False, D(None, 0.0)) == ("ta", False, False)


def test_switch_requires_high_confidence():
    assert L.resolve_language("ta", False, False, D("hi", 0.7)) == ("ta", False, False)
    assert L.resolve_language("ta", False, False, D("hi", 0.98)) == ("hi", False, True)


def test_manual_lock_blocks_switching():
    assert L.resolve_language("ta", False, True, D("hi", 0.99)) == ("ta", False, False)


def test_same_language_updates_romanized_flag_only_when_confident():
    assert L.resolve_language("ta", False, False, D("ta", 0.97, True)) == ("ta", True, False)
    assert L.resolve_language("ta", True, False, D("ta", 0.3, False)) == ("ta", True, False)


# ---- tokenizer / normalisation -------------------------------------------------------------
def test_tokenizer_keeps_indic_vowel_signs_together():
    toks = [t.text for t in L.tokenize(L.normalize_text("தலைவலி இருக்கு"))]
    assert toks == ["தலைவலி", "இருக்கு"]


def test_zero_width_joiners_removed():
    assert "‍" not in L.normalize_text("ക‍")


def test_asr_spacing_differences_tolerated():
    ps = L.symptom_phrases("ta")
    split = L.tokenize(L.normalize_text("எனக்கு தலை வலி"))
    assert {m.key for m in L.find_matches(split, ps)} == {"headache"}


def test_indic_suffix_matches_by_prefix():
    ps = L.symptom_phrases("ta")
    toks = L.tokenize(L.normalize_text("காய்ச்சலாக இருக்கிறது"))
    assert "fever" in {m.key for m in L.find_matches(toks, ps)}


def test_romanized_prefix_does_not_create_false_positive():
    ps = L.symptom_phrases("hi", romanized=True)
    assert not L.find_matches(L.tokenize(L.normalize_text("valid reason")), ps)
