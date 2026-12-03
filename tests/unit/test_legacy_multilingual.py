"""Migrated from the prototype's ``test_multilingual.py`` (which only printed results): now with assertions.

Same ten sentences (fever+headache, chest pain, x five languages), through extraction -> risk with no model and no network.
"""
import pytest

from modules import extraction as X
from modules import language as L, risk as R
from modules.risk import Case

CASES = [
    ("ta", "எனக்கு இரண்டு நாட்களாக காய்ச்சலும் தலைவலியும் உள்ளது", {"fever", "headache"}, False),
    ("te", "నాకు రెండు రోజులుగా జ్వరం మరియు తలనొప్పి ఉంది", {"fever", "headache"}, False),
    ("hi", "मुझे दो दिनों से बुखार और सिरदर्द है", {"fever", "headache"}, False),
    ("kn", "ನನಗೆ ಎರಡು ದಿನಗಳಿಂದ ಜ್ವರ ಮತ್ತು ತಲೆನೋವು ಇದೆ", {"fever", "headache"}, False),
    ("ml", "എനിക്ക് രണ്ട് ദിവസമായി പനിയും തലവേദനയും ഉണ്ട്", {"fever", "headache"}, False),
    ("ta", "எனக்கு மார்பு வலி உள்ளது", {"chest pain"}, True),
    ("te", "నాకు ఛాతి నొప్పి ఉంది", {"chest pain"}, True),
    ("hi", "मुझे सीने में दर्द है", {"chest pain"}, True),
    ("kn", "ನನಗೆ ಎದೆ ನೋವು ಇದೆ", {"chest pain"}, True),
    ("ml", "എനിക്ക് നെഞ്ചുവേദനയുണ്ട്", {"chest pain"}, True),
]


@pytest.mark.parametrize("code,text,symptoms,emergency", CASES, ids=[f"{c[0]}-{i}" for i, c in enumerate(CASES)])
def test_legacy_multilingual_cases(code, text, symptoms, emergency):
    assert L.detect_text_language(text).code == code                       # no dropdown: the script alone identifies the language
    ex = X.extract(text, code)
    assert symptoms <= {s for s, v in ex.symptoms.items() if v}
    a = R.assess(Case(symptoms=ex.symptoms, severity=ex.severity, duration_hours=ex.duration.hours if ex.duration else None))
    if emergency:
        assert a.level == "High" and a.emergency
    else:
        assert a.level in ("Low", "Medium") and not a.emergency
        assert ex.duration is not None and ex.duration.hours == 48        # "two days" parsed in every language
