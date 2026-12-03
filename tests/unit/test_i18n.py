"""Language-file completeness and quality gates (adding a language must stay a data-only change)."""
import json
import re

import pytest

from modules import i18n, language as L

CODES = ["en", "ta", "te", "hi", "kn", "ml"]
NON_EN = [c for c in CODES if c != "en"]
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def test_all_six_languages_loaded_english_first():
    assert list(i18n.load_languages())[0] == "en"
    assert set(i18n.supported_codes()) == set(CODES)


@pytest.mark.parametrize("code", NON_EN)
def test_schema_complete(code):
    rep = i18n.completeness_report()[code]
    assert rep == {"missing": [], "extra": []}


def _walk(obj, path=()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, path + (k,))
    elif isinstance(obj, str):
        yield path, obj


@pytest.mark.parametrize("code", NON_EN)
def test_placeholders_match_english(code):
    en = dict(_walk(i18n.get_language("en").data))
    other = dict(_walk(i18n.get_language(code).data))
    for path, text in other.items():
        if path in en and path[0] in ("ui", "templates", "reasons", "kb", "questions"):
            assert set(PLACEHOLDER.findall(text)) == set(PLACEHOLDER.findall(en[path])), (code, path)


@pytest.mark.parametrize("code", NON_EN)
def test_safety_templates_are_in_native_script(code):
    """Disclaimer, emergency text and risk labels must be written in the target script."""
    t = i18n.get_language(code).data["templates"]
    for key in ("disclaimer", "disclaimer_short", "emergency_title", "emergency_body", "emergency_body_mental"):
        assert L.in_script(t[key], code, min_ratio=0.55), (code, key)
    for lvl in ("Low", "Medium", "High"):
        assert L.in_script(t["level"][lvl], code, min_ratio=0.8)
    # emergency text must carry the number placeholder so tap-to-call matches what is spoken
    assert "{number}" in t["emergency_body"] and "{number}" in t["next"]["High"]


@pytest.mark.parametrize("code", NON_EN)
def test_ui_strings_use_target_script(code):
    ui = i18n.get_language(code).data["ui"]
    for key in ("greeting", "send", "mic_start", "result_title", "history", "consent_accept"):
        assert L.in_script(ui[key], code, min_ratio=0.5), (code, key)


@pytest.mark.parametrize("code", NON_EN)
def test_every_question_translated_in_script(code):
    qs = i18n.get_language(code).data["questions"]
    en = i18n.get_language("en").data["questions"]
    assert set(qs) == set(en)
    for qid, text in qs.items():
        assert L.in_script(text, code, min_ratio=0.5), (code, qid)


def test_question_bank_ids_all_have_text():
    bank = json.loads((i18n.LANG_DIR.parent / "question_bank.json").read_text("utf-8"))
    ids = set()

    def collect(o):
        if isinstance(o, dict):
            if "id" in o and isinstance(o["id"], str):
                ids.add(o["id"])
            for v in o.values():
                collect(v)
        elif isinstance(o, list):
            for v in o:
                collect(v)

    collect(bank)
    assert ids, "no questions found in bank"
    for code in CODES:
        missing = [q for q in ids if i18n.question_text(code, q) == q]
        assert not missing, (code, missing)


def test_lookup_falls_back_to_english_then_key():
    assert i18n.ui("xx", "send") == i18n.ui("en", "send")
    assert i18n.ui("ta", "no_such_key") == "no_such_key"
    assert i18n.template("ta", "call_button", number="108").endswith("108 ".strip()) or "108" in i18n.template("ta", "call_button", number="108")


def test_fill_leaves_unknown_placeholders():
    assert i18n.fill("a {x} {y}", {"x": 1}) == "a 1 {y}"


def test_symptom_display_translated():
    for code in NON_EN:
        assert i18n.symptom_display(code, "fever") != "fever"
    assert i18n.symptom_display("ta", "not-a-symptom") == "not-a-symptom"


def test_all_languages_share_the_same_symptom_keys():
    ref = set(i18n.get_language("en").data["symptoms"])
    for code in NON_EN:
        assert set(i18n.get_language(code).data["symptoms"]) == ref


@pytest.mark.parametrize("code", CODES)
def test_every_symptom_variant_resolves_to_its_own_symptom(code):
    lang = i18n.get_language(code)
    ps = L.symptom_phrases(code)
    for key, entry in lang.data["symptoms"].items():
        for phrase in [entry["display"], *entry["variants"]]:
            toks = L.tokenize(L.normalize_text(phrase), L.break_words(code))
            assert {m.key for m in L.find_matches(toks, ps)} == {key}, (code, key, phrase)
