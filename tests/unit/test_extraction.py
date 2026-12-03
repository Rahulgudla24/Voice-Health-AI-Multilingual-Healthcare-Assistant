"""Rule-based extraction: symptoms, negation, corrections, durations, demographics, answers."""
import pytest

from modules import extraction as X

# (language, text, present symptoms, denied symptoms)
SYMPTOM_CASES = [
    ("en", "I have no fever but severe headache", {"headache"}, {"fever"}),
    ("en", "no fever or cough, only a sore throat", {"sore throat"}, {"fever", "cough"}),
    ("en", "fever, vomiting and diarrhea since yesterday", {"fever", "vomiting", "diarrhea"}, set()),
    ("ta", "எனக்கு காய்ச்சல் இல்லை ஆனால் தலைவலி இருக்கு", {"headache"}, {"fever"}),
    ("ta", "இருமல் இருக்கு காய்ச்சல் இல்லை", {"cough"}, {"fever"}),
    ("te", "నాకు జ్వరం లేదు కానీ తలనొప్పి ఉంది", {"headache"}, {"fever"}),
    ("hi", "मुझे बुखार नहीं है लेकिन सिरदर्द है", {"headache"}, {"fever"}),
    ("hi", "सीने में दर्द और सांस लेने में तकलीफ़ है", {"chest pain", "difficulty breathing"}, set()),
    ("kn", "ನನಗೆ ಜ್ವರ ಇಲ್ಲ ಆದರೆ ತಲೆನೋವು ಇದೆ", {"headache"}, {"fever"}),
    ("ml", "എനിക്ക് പനി ഇല്ല പക്ഷേ തലവേദന ഉണ്ട്", {"headache"}, {"fever"}),
    ("ml", "നെഞ്ചുവേദനയും ശ്വാസതടസ്സവും ഉണ്ട്", {"chest pain", "difficulty breathing"}, set()),
]


@pytest.mark.parametrize("code,text,present,denied", SYMPTOM_CASES)
def test_symptoms_and_negation(code, text, present, denied):
    ex = X.extract(text, code)
    assert present <= set(ex.present())
    assert denied <= set(ex.denied())
    assert not (denied & set(ex.present()))


def test_correction_latest_statement_wins():
    assert X.extract_symptoms("I have fever, actually no fever", "en")["fever"] is False
    assert X.extract_symptoms("no fever. wait, I do have a fever", "en")["fever"] is True


def test_implied_base_symptoms():
    s = X.extract_symptoms("I have a high fever and vomiting blood", "en")
    assert s["fever"] and s["high fever"] and s["vomiting"] and s["vomiting blood"]


def test_bare_temperature_word_is_not_a_fever():
    assert "fever" not in X.extract_symptoms("what is a normal temperature", "en")


def test_english_words_understood_inside_indic_session():
    assert X.extract_symptoms("I have fever", "ta").get("fever") is True


def test_romanized_symptoms():
    assert X.extract_symptoms("mujhe bukhar hai aur sar dard", "hi", True) == {"fever": True, "headache": True}
    assert X.extract_symptoms("enakku kaaichal illai thalaivali irukku", "ta", True).get("headache") is True


def test_unrelated_text_gives_nothing():
    assert X.extract("hello how are you", "en").symptoms == {}


# ---- duration -------------------------------------------------------------------------------
@pytest.mark.parametrize("code,text,hours", [
    ("en", "for 2 days", 48), ("en", "since three weeks", 504), ("en", "about 5 hours", 5), ("en", "2-3 days", 72),
    ("en", "since yesterday", 24), ("en", "a few days", 72),
    ("ta", "இரண்டு நாட்களாக", 48), ("hi", "तीन दिन से", 72), ("te", "మూడు రోజులుగా", 72),
    ("kn", "ಎರಡು ದಿನಗಳಿಂದ", 48), ("ml", "മൂന്ന് ദിവസമായി", 72), ("hi", "३ दिन से", 72),
    ("hi", "3 din se", 72),
])
def test_duration(code, text, hours):
    d = X.parse_duration(text, code)
    assert d is not None and d.hours == pytest.approx(hours)


def test_duration_none_when_absent():
    assert X.parse_duration("I have a headache", "en") is None


def test_bare_number_means_days_only_when_asked():
    assert X.parse_duration("3", "en") is None
    assert X.parse_duration("3", "en", bare_number_unit="day").hours == 72


def test_format_duration_localised():
    assert X.format_duration(X.Duration(48, 2, "day"), "en") == "2 days"
    assert X.format_duration(X.Duration(24, 1, "day"), "en") == "1 day"
    assert "நாட்கள்" in X.format_duration(X.Duration(48, 2, "day"), "ta")
    assert X.format_duration(None, "en")  # "unknown" text, never raises
    assert X.format_duration(X.Duration(24, None, None, "yesterday"), "en") == "1 day"


def test_age_is_not_mistaken_for_duration():
    ex = X.extract("My mother is 70 years old and has a cough since yesterday", "en")
    assert ex.age == 70 and ex.duration.hours == 24 and ex.third_person and ex.sex == "female"


# ---- severity / onset / temperature / age / sex ---------------------------------------------
def test_severity_words_and_scale():
    assert X.parse_severity("it is unbearable", "en") == "severe"
    assert X.parse_severity("mild", "en") == "mild"
    assert X.parse_severity("7/10", "en") == "severe" and X.parse_severity("5 out of 10", "en") == "moderate"
    assert X.parse_severity("तेज़ दर्द", "hi") == "severe"
    assert X.parse_severity("mild and severe", "en") == "severe"          # cautious


def test_severity_word_inside_symptom_phrase_is_ignored():
    assert X.extract("high fever", "en").severity is None
    assert X.extract("तेज़ बुखार", "hi").severity is None


def test_onset():
    assert X.parse_onset("it started suddenly", "en") == "sudden"
    assert X.parse_onset("धीरे-धीरे बढ़ा", "hi") == "gradual"


def test_temperature_units_and_ranges():
    assert X.parse_temperature("temperature 101.5 F", "en") == pytest.approx(38.6, abs=0.05)
    assert X.parse_temperature("38.5°C", "en") == 38.5
    assert X.parse_temperature("102 degree", "hi") == pytest.approx(38.9, abs=0.05)
    assert X.parse_temperature("I am 45", "en") is None                    # no unit -> not a temperature
    assert X.parse_temperature("101", "en", bare=True) == pytest.approx(38.3, abs=0.05)


@pytest.mark.parametrize("code,text,age", [
    ("en", "I am 45", 45), ("en", "a 30 year old woman", 30), ("en", "age 7", 7), ("en", "6 months old", 0.5),
    ("ta", "55 வயது", 55), ("hi", "30 साल की महिला", 30), ("te", "నాకు 40 వయసు", 40), ("ml", "50 വയസ്സ്", 50),
    ("hi", "30 saal ki mahila", 30),
])
def test_age(code, text, age):
    assert X.parse_age(text, code) == pytest.approx(age, abs=0.01)


def test_age_requires_marker_in_free_text():
    assert X.parse_age("I have had it for 5", "en") is None
    assert X.parse_age("5", "en", bare=True) == 5


def test_sex_and_pregnancy():
    assert X.parse_sex("my wife has fever", "en") == "female"
    assert X.parse_sex("he and she are sick", "en") is None
    assert X.parse_sex("पुरुष", "hi", answering=True) == "male"
    assert X.parse_pregnancy("I am pregnant", "en") is True
    assert X.parse_pregnancy("I am not pregnant", "en") is False
    assert X.parse_pregnancy("நான் கர்ப்பமாக இல்லை", "ta") in (False, None)
    assert X.parse_pregnancy("headache", "en") is None


def test_conditions():
    assert X.parse_conditions("I have diabetes and high blood pressure", "en") == (["diabetes", "hypertension"], False)
    present, none = X.parse_conditions("no diabetes", "en")
    assert present == [] and none
    assert X.parse_conditions("मुझे मधुमेह है", "hi")[0] == ["diabetes"]


def test_third_person():
    assert X.extract("my son has fever", "en").third_person
    assert not X.extract("I have fever", "en").third_person


# ---- answers --------------------------------------------------------------------------------
@pytest.mark.parametrize("code,text,kind", [
    ("en", "yes", "yes"), ("en", "no, not really", "no"), ("en", "yes a little", "yes"),
    ("en", "I don't know", "skip"), ("en", "assessment now", "finish"), ("en", "maybe?", "unclear"),
    ("ta", "இல்லை", "no"), ("ta", "ஆமா இருக்கு", "yes"), ("hi", "नहीं", "no"), ("hi", "haan", "yes"),
    ("hi", "nahi", "no"), ("ml", "ഇല്ല", "no"), ("kn", "ಹೌದು", "yes"), ("te", "లేదు", "no"), ("te", "అవును", "yes"),
    ("ta", "yes", "yes"),                                   # English reply inside an Indic session
])
def test_yes_no_answers(code, text, kind):
    assert X.parse_answer("yesno", text, code).kind == kind


def test_finish_beats_everything():
    assert X.parse_answer("yesno", "no more questions", "en").kind == "finish"


def test_typed_answers():
    pa = X.parse_answer
    assert pa("age", "45", "en").value == 45
    assert pa("duration", "two weeks", "en").value.hours == 336
    assert pa("severity", "pretty mild", "en").value == "mild"
    assert pa("temperature", "not measured", "en").kind == "skip"
    assert pa("temperature", "38 C", "en").value == 38.0
    assert pa("conditions", "none", "en").kind == "none"
    assert pa("conditions", "diabetes", "en").value == ["diabetes"]
    assert pa("text", "paracetamol", "en").value == "paracetamol"
    assert pa("text", "no", "en").kind == "none"
    assert pa("yesno", "", "en").kind == "unclear"
    assert pa("sex", "f", "en").value == "female"


# ---- merging / LLM payload validation ------------------------------------------------------
def test_merge_present_wins_and_fills_gaps():
    rule = X.Extraction(symptoms={"fever": False}, severity=None, age=30)
    llm = X.Extraction(symptoms={"fever": True, "cough": True}, severity="severe", age=99)
    out = X.merge_extractions(rule, llm)
    assert out.symptoms == {"fever": True, "cough": True}
    assert out.severity == "severe" and out.age == 30                      # rules keep what they found


def test_llm_payload_is_restricted_to_known_vocabulary():
    ex = X.extraction_from_llm({
        "symptoms": [{"name": "fever", "present": True}, {"name": "made-up disease", "present": True}, "cough"],
        "severity": "catastrophic", "age_years": 400, "sex": "robot", "conditions": ["diabetes", "xyz"],
        "duration_hours": 48, "temperature_c": 90, "onset": "sudden", "pregnant": "yes",
    })
    assert ex.symptoms == {"fever": True, "cough": True}
    assert ex.severity is None and ex.age is None and ex.sex is None and ex.temperature_c is None
    assert ex.conditions == ["diabetes"] and ex.duration.hours == 48 and ex.onset == "sudden" and ex.pregnant is None
    assert X.extraction_from_llm("junk") is None
