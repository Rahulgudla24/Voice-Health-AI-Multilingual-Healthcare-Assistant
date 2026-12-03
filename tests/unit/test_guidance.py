"""Guidance: result card, emergency block, knowledge base integrity, generated-text safety scan."""
import json
import re

import pytest

from config import Config
from modules import dialogue as D
from modules import guidance as G
from modules import i18n
from modules import language as L
from modules import risk as R

LANGS = i18n.supported_codes()


@pytest.fixture(scope="module")
def engine():
    return D.DialogueEngine(Config(testing=True).validate())


def result_for(engine, text, lang_hint=None, country="IN", llm=None, mosquito=False):
    st = D.new_state(lang_hint, bool(lang_hint))
    engine.first_question(st)
    engine.handle_message(st, text)
    if mosquito:
        st["facts"]["slots"]["fever.mosquito_exposure"] = True
    turn = engine.handle_message(st, "", assess_now=True)
    return st, turn.assessment, G.build_result(st, turn.assessment, country_code=country, llm=llm)


# ---- countries & emergency block ---------------------------------------------------------------------------------
def test_india_shows_112_first_and_108_as_ambulance():
    c = G.country("in")
    assert c["emergency"] == "112" and c["ambulance"] == "108" and c["verified"] and c["code"] == "IN"
    blk = G.emergency_block("en", "IN")
    assert blk["call"]["tel"] == "tel:112" and blk["ambulance"]["tel"] == "tel:108"
    assert blk["helpline"] is None                                     # medical emergency: no mental-health line
    assert G.emergency_block("en", "IN", kind="mental")["helpline"]["tel"] == "tel:14416"


def test_unknown_country_falls_back_to_generic_and_none_means_default():
    assert G.country("ZZ")["code"] == "OTHER" and G.country(None)["code"] == "IN"
    assert G.emergency_block("en", "US")["call"]["number"] == "911"
    assert {c["code"] for c in G.countries_public()} >= {"IN", "US", "GB", "OTHER"}


def test_tel_links_contain_only_digits_and_plus():
    for code in G.load_countries()["countries"]:
        for kind in ("medical", "mental"):
            blk = G.emergency_block("en", code, kind=kind)
            for part in (blk["call"], blk["ambulance"], blk["helpline"]):
                if part:
                    assert re.fullmatch(r"tel:\+?\d+", part["tel"]), part


def test_hospital_url_with_and_without_coordinates():
    assert G.hospital_url().startswith("https://www.google.com/maps/search/")
    assert "@12.97160,77.59460" in G.hospital_url(12.9716, 77.5946)
    assert "@" not in G.hospital_url(999, 999)                              # invalid coordinates are ignored


@pytest.mark.parametrize("code", LANGS)
def test_emergency_block_is_localised_in_every_language(code):
    for kind in ("medical", "mental"):
        blk = G.emergency_block(code, "IN", kind)
        for text in (blk["title"], blk["body"], blk["call"]["label"], blk["hospital"]["label"], blk["speak"]):
            assert text and "{" not in text
        assert "112" in blk["body"]
        if kind == "mental":
            assert "14416" in blk["body"]
        if code != "en":
            assert L.in_script(blk["body"], code, min_ratio=0.3) and L.in_script(blk["title"], code, min_ratio=0.5)


# ---- result card ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("code,text", [
    ("en", "mild common cold and sore throat for 2 days, I am 28 years old"),
    ("ta", "லேசான தலைவலி ஒரு நாளாக இருக்கு, எனக்கு 35 வயது"),
    ("hi", "बुखार और बदन दर्द और खांसी चार दिन से है, मध्यम, मैं 40 साल का हूँ"),
    ("te", "ఛాతీ నొప్పి ఉంది, నాకు 55 వయసు"),
    ("kn", "ವಾಂತಿ ಮತ್ತು ಭೇದಿ ಎರಡು ದಿನಗಳಿಂದ ಇದೆ, ಮಧ್ಯಮ, ನನಗೆ 30 ವಯಸ್ಸು"),
    ("ml", "നെഞ്ചുവേദന ഉണ്ട്, എനിക്ക് 55 വയസ്സ്"),
])
def test_result_is_complete_localised_and_always_carries_the_disclaimer(engine, code, text):
    st, a, r = result_for(engine, text)
    assert r["lang"] == code and r["level"] == a.level
    assert r["disclaimer"] == i18n.template(code, "disclaimer") and i18n.template(code, "disclaimer_short") in r["speak"]
    assert r["no_diagnosis"] and r["headline"] and r["next_steps"] and r["why"] and r["level_label"] == i18n.template(code, "level", a.level)
    blob = json.dumps(r, ensure_ascii=False)
    assert "{doctor}" not in blob and "{number}" not in blob and "missing." not in blob
    if code != "en":
        for field in ("headline", "level_label", "disclaimer"):
            assert L.in_script(r[field], code, min_ratio=0.3), field
        assert all(L.in_script(s, code, min_ratio=0.3) for s in r["next_steps"])
    if a.emergency:
        assert r["emergency"] and r["emergency"]["call"]["tel"] == "tel:112" and r["home_care"] == [] and r["explanation"] is None
        assert str(r["emergency"]["number"]) in " ".join(r["next_steps"])
    else:
        assert r["emergency"] is None


def test_medium_result_has_doctor_home_care_warning_signs_and_sources(engine):
    st, a, r = result_for(engine, "fever, body ache and cough for 4 days, moderate, I am 40 years old")
    assert r["level"] == "Medium" and "general physician" in r["next_steps"][0] and r["doctor"] == "general physician"
    assert r["home_care"] and r["warning_signs"] and r["see_doctor"]
    assert {s["id"] for s in r["sources"]} == {"hse_fever", "wales_cough"}
    assert all(s["url"].startswith("https://") for s in r["sources"])
    assert {row["key"] for row in r["facts"]} >= {"duration", "severity", "age"}


def test_low_result_and_children_get_the_paediatrician_hint(engine):
    st, a, r = result_for(engine, "mild headache since yesterday, I am 35 years old")
    assert r["level"] == "Low" and r["home_care"] and r["doctor"] == ""
    _, a2, r2 = result_for(engine, "fever for 4 days, moderate, my son is 4 years old")
    assert r2["doctor"] == "children's doctor (paediatrician)" if a2.level == "Medium" else True


def test_dengue_warning_only_with_fever_and_mosquito_exposure(engine):
    text = "fever for 2 days, moderate, I am 30 years old"
    _, _, plain = result_for(engine, text)
    _, _, dengue = result_for(engine, text, mosquito=True)
    warn = i18n.kb_text("en", "warn_dengue")
    assert warn not in plain["warning_signs"] and warn in dengue["warning_signs"]
    assert "cdc_dengue" in {s["id"] for s in dengue["sources"]} and "cdc_dengue" not in {s["id"] for s in plain["sources"]}


def test_mental_emergency_has_helpline_and_cites_tele_manas_only_then(engine):
    _, a, r = result_for(engine, "I have suicidal thoughts")
    assert r["emergency"]["kind"] == "mental" and r["emergency"]["helpline"]["number"] == "14416"
    assert "iitk_telemanas" in {s["id"] for s in r["sources"]}
    _, _, r2 = result_for(engine, "chest pain")
    assert "iitk_telemanas" not in {s["id"] for s in r2["sources"]} and "livelaw_112" in {s["id"] for s in r2["sources"]}


def test_other_country_uses_its_own_numbers(engine):
    _, _, r = result_for(engine, "chest pain", country="US")
    assert r["emergency"]["number"] == "911" and "911" in r["headline"] and r["emergency"]["ambulance"] is None


def test_document_findings_are_listed_and_flagged(engine):
    st = D.new_state()
    engine.first_question(st)
    engine.handle_message(st, "fatigue for 2 days, mild, I am 30 years old")
    engine.sync_findings(st, [{"kind": "lab", "id": "hemoglobin", "name": "Hemoglobin", "value": 8.1, "unit": "g/dL", "flag": "low", "confirmed": True},
                              {"kind": "lab", "id": "wbc", "name": "WBC", "value": 6, "unit": "10^3/uL", "flag": "normal", "confirmed": True},
                              {"kind": "lab", "id": "glucose", "name": "Glucose", "flag": "high", "confirmed": False}])
    a = engine.assess(st)
    r = G.build_result(st, a)
    assert [f["name"] for f in r["findings"]] == ["Hemoglobin", "WBC"] and r["findings"][0]["flag_label"]
    assert r["document_used"] and any("Hemoglobin" in w for w in r["why"])


def test_insufficient_information_result(engine):
    st = D.new_state()
    a = R.assess(D.build_case(st))
    r = G.build_result(st, a)
    assert r["level"] == R.INSUFFICIENT and r["next_steps"] and r["home_care"] == [] and r["emergency"] is None


# ---- knowledge base integrity ---------------------------------------------------------------------------------------------
def test_every_statement_key_exists_in_every_language():
    kb = G.load_knowledge()
    keys = {k for t in kb["topics"].values() for sec in ("home_care", "warning", "see_doctor") for k in t[sec]}
    for code in LANGS:
        have = set(i18n.get_language(code).data["kb"])
        assert keys <= have, (code, keys - have)


def test_sources_are_real_looking_dated_and_support_existing_statements():
    kb = G.load_knowledge()
    used = {sid for t in kb["topics"].values() for sid in t["sources"]}
    assert used == set(kb["sources"])
    for sid, s in kb["sources"].items():
        assert s["url"].startswith("https://") and s["retrieved"] and s["publisher"] and s["supports"], sid
        topic_keys = {k for t in kb["topics"].values() if sid in t["sources"] for sec in ("home_care", "warning", "see_doctor") for k in t[sec]}
        assert set(s["supports"]) <= topic_keys, (sid, set(s["supports"]) - topic_keys)


def test_every_symptom_gets_some_guidance_via_fallback():
    out = G.select_knowledge({"hiccups"}, {})
    assert out["topics"] == ["general"] and out["home_care"] and out["warning"]


def test_caps_and_dedupe_in_selection():
    out = G.select_knowledge({"fever", "cough", "vomiting", "headache", "rash", "sore throat", "back pain"}, {})
    assert len(out["home_care"]) <= G.MAX_HOME_CARE and len(out["warning"]) <= G.MAX_WARNINGS
    assert len(set(out["home_care"])) == len(out["home_care"]) and out["home_care"][-1] == "no_self_medicate"


def test_next_step_lists_exist_for_every_level_and_language():
    for code in LANGS:
        for level in ("Low", "Medium", "High", "Insufficient Information"):
            assert i18n.template_list(code, "steps", level, number="112", doctor="x")
        assert len(i18n.template_list(code, "steps", "High")) == len(i18n.template_list("en", "steps", "High"))


# ---- safety scan + optional LLM prose -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,bad", [
    ("Take 500 mg of paracetamol every 6 hours", True), ("take two tablets daily", True), ("You have pneumonia", True),
    ("You have a bacterial infection", True), ("You were diagnosed with diabetes", True), ("The doctor will prescribe an antibiotic", True),
    ("Rest, drink water and see a doctor soon. Only a doctor can diagnose.", False), ("Your fever has lasted 4 days, which is why a doctor visit is advised.", False),
])
def test_violates_safety(text, bad):
    assert G.violates_safety(text) is bad


class FakeLlm:
    available = True
    enabled = True

    def __init__(self, text):
        self.text, self.calls = text, 0

    def localized_text(self, task, content, lang):
        self.calls += 1
        assert "PRELIMINARY" in task and "disease" in task
        return self.text


def test_llm_explanation_is_included_when_safe_and_dropped_when_not(engine):
    text = "mild common cold and sore throat for 2 days, I am 28 years old"
    ok = FakeLlm("This is only a first check. Rest and see a doctor if you feel worse.")
    assert result_for(engine, text, llm=ok)[2]["explanation"]["text"].startswith("This is only")
    assert result_for(engine, text, llm=FakeLlm("You have the flu, take 500 mg paracetamol"))[2]["explanation"] is None
    assert result_for(engine, text, llm=FakeLlm("x" * 700))[2]["explanation"] is None
    assert result_for(engine, text, llm=FakeLlm(None))[2]["explanation"] is None


def test_llm_is_never_asked_to_write_emergency_text(engine):
    llm = FakeLlm("anything")
    _, _, r = result_for(engine, "chest pain", llm=llm)
    assert llm.calls == 0 and r["emergency"]


def test_offline_note_when_llm_configured_but_down(engine):
    class Down:
        enabled, available = True, False
    _, _, r = result_for(engine, "mild headache since yesterday, I am 35 years old", llm=Down())
    assert i18n.template("en", "assistant_offline_note") in r["notes"]
    _, _, r2 = result_for(engine, "mild headache since yesterday, I am 35 years old", llm=None)
    assert i18n.template("en", "assistant_offline_note") not in r2["notes"]
