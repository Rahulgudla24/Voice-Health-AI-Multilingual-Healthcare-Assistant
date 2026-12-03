"""Risk engine: rules, red flags, modifiers, uncertainty escalation, labs, LLM second opinion, rendering."""
import json

import pytest

from modules import extraction as X
from modules import i18n, language as L, risk as R
from modules.risk import Case

FIX = __import__("pathlib").Path(__file__).resolve().parents[1] / "fixtures"


def case_from_text(text, lang="en", **over):
    ex = X.extract(text, lang)
    c = Case(symptoms=ex.symptoms, severity=ex.severity, duration_hours=ex.duration.hours if ex.duration else None,
             duration=ex.duration.to_dict() if ex.duration else None, onset=ex.onset, age_years=ex.age, sex=ex.sex,
             pregnant=ex.pregnant, conditions=ex.conditions, temperature_c=ex.temperature_c)
    for k, v in over.items():
        setattr(c, k, v)
    return c


def lvl(**kw):
    syms = kw.pop("symptoms")
    return R.assess(Case(symptoms={s: True for s in syms}, **kw))


# ---- legacy sample patients (migrated) --------------------------------------------------------
# P04 was "High" in the 2-threshold prototype. It is re-baselined to Medium: moderate abdominal pain
# + vomiting since yesterday, no red flag, is "see a doctor within 24-48 h" (see CHANGELOG).
LEGACY_OVERRIDES = {"P04": "Medium"}


@pytest.mark.parametrize("p", json.loads((FIX / "legacy_sample_patients.json").read_text()), ids=lambda p: p["id"])
def test_legacy_sample_patients(p):
    got = R.assess(case_from_text(p["text"])).level
    assert got == LEGACY_OVERRIDES.get(p["id"], p["expected_level"])


# ---- rules data sanity -------------------------------------------------------------------------
def test_rules_cover_every_canonical_symptom_and_flag_references_exist():
    rules = R.load_rules()
    vocab = set(i18n.get_language("en").data["symptoms"])
    assert vocab <= set(rules["symptom_weights"])
    for rule in rules["red_flags"]:
        assert set(rule.get("any", []) + rule.get("all", [])) <= vocab, rule["id"]
        assert rule["tier"] in ("emergency", "urgent")
    for combo in rules["combos"]:
        assert set(combo["all"]) <= vocab
    assert rules["thresholds"]["medium"] < rules["thresholds"]["high"]


@pytest.mark.parametrize("sym", ["chest pain", "heart attack", "difficulty breathing", "blue lips", "severe bleeding", "vomiting blood",
                                 "coughing blood", "loss of consciousness", "seizure", "confusion", "stroke symptoms", "slurred speech",
                                 "sudden weakness", "severe allergic reaction", "stiff neck", "sudden severe headache", "suicidal thoughts"])
def test_every_emergency_symptom_is_high_even_alone_and_mild(sym):
    a = lvl(symptoms=[sym], severity="mild")
    assert a.level == "High" and a.emergency and a.red_flags and sym in a.red_flags[0].symptoms


def test_red_flags_always_win_over_reassuring_context():
    a = lvl(symptoms=["chest pain", "cold"], severity="mild", age_years=25, duration_hours=1)
    assert a.level == "High"


def test_mental_health_flag_is_a_distinct_emergency_kind():
    a = lvl(symptoms=["suicidal thoughts"])
    assert a.emergency_kind == "mental" and not a.followup_recommended
    assert lvl(symptoms=["chest pain"]).emergency_kind == "medical"


def test_followup_only_when_every_flag_allows_it():
    assert lvl(symptoms=["chest pain"]).followup_recommended
    assert not lvl(symptoms=["chest pain", "seizure"]).followup_recommended


# ---- contextual flags ----------------------------------------------------------------------------
def test_fever_in_a_young_infant_is_an_emergency_but_not_in_adults():
    assert lvl(symptoms=["fever"], age_years=0.1).level == "High"
    assert lvl(symptoms=["fever"], age_years=30, severity="mild").level != "High"
    assert lvl(symptoms=["fever"], age_years=None, severity="mild").level != "High"


def test_pregnancy_contexts():
    assert lvl(symptoms=["severe bleeding"], pregnant=True).emergency
    assert lvl(symptoms=["abdominal pain"], severity="severe", pregnant=True).emergency
    assert not lvl(symptoms=["abdominal pain"], severity="mild", pregnant=True).emergency
    assert lvl(symptoms=["headache", "vision change"], pregnant=True).emergency
    assert not lvl(symptoms=["headache", "vision change"], pregnant=False).emergency


@pytest.mark.parametrize("sym", ["blood in stool", "blood in urine", "vision change", "dehydration", "wheezing"])
def test_urgent_flags_floor_at_medium_but_do_not_interrupt(sym):
    a = lvl(symptoms=[sym], severity="mild", age_years=30, conditions_known=True, duration_hours=5)
    assert a.level in ("Medium", "High") and not a.emergency


# ---- scoring and modifiers -----------------------------------------------------------------------
def test_common_cold_is_low_and_scores_are_monotonic_in_severity():
    base = dict(symptoms=["cold", "sore throat"], age_years=30, duration_hours=24, conditions_known=True)
    scores = [lvl(severity=s, **base).score for s in ("mild", "moderate", "severe")]
    assert scores == sorted(scores) and scores[0] < scores[-1]
    assert lvl(severity="mild", **base).level == "Low"


def test_modifiers_raise_scores():
    base = dict(symptoms=["fever", "headache"], severity="moderate", duration_hours=24, conditions_known=True)
    plain = lvl(age_years=30, **base).score
    assert lvl(age_years=80, **base).score > plain          # elderly
    assert lvl(age_years=0.5, **base).score > plain         # infant
    assert lvl(age_years=30, pregnant=True, **base).score > plain
    assert lvl(age_years=30, **{**base, "conditions": ["diabetes", "heart disease"]}).score > plain
    assert lvl(age_years=30, temperature_c=40.2, **base).score > plain
    assert lvl(age_years=30, **{**base, "duration_hours": 200}).score > plain
    assert lvl(age_years=30, onset="sudden", **base).score > plain


def test_condition_points_are_capped():
    base = dict(symptoms=["cough"], age_years=30, severity="mild", duration_hours=1)
    many = lvl(conditions=list(R.load_rules()["condition_points"]), **base).score
    assert many - lvl(**base).score <= R.load_rules()["condition_cap"]


def test_combo_rules_fire_and_are_explained():
    a = lvl(symptoms=["fever", "rash"], severity="mild", age_years=30, duration_hours=10, conditions_known=True)
    assert any(r.code == "combo" and set(r.params["items"]) == {"fever", "rash"} for r in a.reasons)


def test_prolonged_cough_floors_at_medium():
    assert lvl(symptoms=["cough"], severity="mild", age_years=30, duration_hours=24 * 30, conditions_known=True).level == "Medium"


def test_high_fever_not_double_counted_with_implied_fever():
    both = lvl(symptoms=["high fever", "fever"], severity="mild", age_years=30, conditions_known=True, duration_hours=5)
    single = lvl(symptoms=["high fever"], severity="mild", age_years=30, conditions_known=True, duration_hours=5)
    assert both.score == single.score


def test_no_symptoms_is_insufficient_information():
    a = R.assess(Case(symptoms={"fever": False}))
    assert a.level == R.INSUFFICIENT and a.score == 0 and not a.red_flags
    assert R.assess(Case()).level == R.INSUFFICIENT


# ---- uncertainty and "what would change" ------------------------------------------------------------
def test_thin_information_near_threshold_escalates():
    # score 3.6 (< 4) with nothing else known -> low confidence -> Medium instead of Low
    thin = lvl(symptoms=["abdominal pain", "nausea"], severity=None)           # (2+1)*1.2 = 3.6
    assert thin.confidence_label == "low" and thin.level == "Medium" and any(r.code == "uncertainty" for r in thin.reasons)
    full = lvl(symptoms=["abdominal pain", "nausea"], severity="mild", age_years=30, duration_hours=5, conditions_known=True)
    assert full.level == "Low"                                                 # same symptoms, complete picture


def test_confidence_labels():
    assert lvl(symptoms=["cough"]).confidence_label == "low"
    full = lvl(symptoms=["cough"], severity="mild", age_years=30, duration_hours=5, conditions_known=True)
    assert full.confidence_label == "high" and full.confidence == 1.0


def test_what_would_change_lists_missing_fields_that_could_raise_the_level():
    a = lvl(symptoms=["abdominal pain"], severity="moderate", duration_hours=10)
    assert set(a.would_change) <= {"age", "conditions", "pregnancy", "severity", "duration"} and a.would_change
    done = lvl(symptoms=["cough"], severity="mild", age_years=30, duration_hours=5, conditions_known=True, pregnant=False)
    assert done.would_change == []
    assert lvl(symptoms=["chest pain"]).would_change == []


def test_doctor_hint():
    assert lvl(symptoms=["cough"], age_years=6).doctor == "pediatrician"
    assert lvl(symptoms=["cough"], age_years=30, pregnant=True).doctor == "obstetrician"
    assert lvl(symptoms=["cough"], age_years=30).doctor == "general"
    assert lvl(symptoms=["chest pain"]).doctor == "emergency"


# ---- documents ----------------------------------------------------------------------------------------
def lab(id_, flag, confirmed=True, name=None):
    return {"kind": "lab", "id": id_, "name": name or id_.title(), "flag": flag, "confirmed": confirmed}


def test_unconfirmed_findings_are_ignored():
    base = dict(symptoms=["fatigue"], severity="mild", age_years=30, duration_hours=5, conditions_known=True)
    plain = lvl(**base).score
    assert lvl(findings=[lab("hemoglobin", "low", confirmed=False)], **base).score == plain
    assert lvl(findings=[lab("hemoglobin", "low")], **base).score > plain


def test_lab_symptom_combination_and_critical_floor():
    base = dict(symptoms=["fatigue"], severity="mild", age_years=30, duration_hours=5, conditions_known=True)
    a = lvl(findings=[lab("hemoglobin", "critical_low")], **base)
    assert a.level in ("Medium", "High") and any(r.code == "lab_abnormal" for r in a.reasons)
    glucose = lvl(findings=[lab("glucose", "high")], symptoms=["vomiting"], severity="mild", age_years=30, duration_hours=5, conditions_known=True)
    assert glucose.level in ("Medium", "High")
    normal = lvl(findings=[lab("hemoglobin", "normal")], **base)
    assert normal.score == lvl(**base).score


def test_critical_oxygen_saturation_is_an_emergency():
    a = lvl(findings=[{"kind": "vital", "id": "spo2", "name": "SpO2", "flag": "critical_low", "confirmed": True}],
            symptoms=["cough"], severity="mild")
    assert a.level == "High" and a.emergency and a.red_flags[0].lab == "SpO2"


def test_findings_alone_without_symptoms_can_be_assessed():
    a = R.assess(Case(findings=[lab("platelets", "critical_low")]))
    assert a.level != R.INSUFFICIENT


# ---- LLM second opinion ---------------------------------------------------------------------------------
class FakeLlm:
    def __init__(self, level=None, available=True):
        self.level, self.available, self.seen = level, available, None

    def second_opinion(self, summary, vocab):
        self.seen = summary
        return {"level": self.level} if self.level else None


MILD = dict(symptoms=["cough"], severity="mild", age_years=30, duration_hours=5, conditions_known=True)


def test_llm_can_only_raise_the_level():
    up = lvl(**MILD)
    llm = FakeLlm("Medium")
    a = R.assess(Case(symptoms={"cough": True}, severity="mild", age_years=30, duration_hours=5, conditions_known=True), llm=llm)
    assert up.level == "Low" and a.level == "Medium" and a.rule_level == "Low" and a.llm_level == "Medium" and a.disagreement
    assert any(r.code == "llm_escalation" for r in a.reasons)
    down = R.assess(Case(symptoms={"cough": True, "fever": True}, severity="moderate", age_years=30, duration_hours=100, conditions_known=True),
                    llm=FakeLlm("Low"))
    assert down.level != "Low" and down.llm_level == "Low" and down.disagreement


def test_llm_not_consulted_for_emergencies_or_when_unavailable_and_summary_is_deidentified():
    llm = FakeLlm("Low")
    R.assess(Case(symptoms={"chest pain": True}), llm=llm)
    assert llm.seen is None
    R.assess(Case(symptoms={"cough": True}), llm=FakeLlm("High", available=False))
    llm2 = FakeLlm("Low")
    R.assess(Case(symptoms={"cough": True}, age_years=34, sex="female"), llm=llm2)
    assert llm2.seen["age_group"] == "adult" and "34" not in json.dumps(llm2.seen)
    assert R.assess(Case(symptoms={"cough": True}), llm=FakeLlm(None)).llm_level is None


# ---- rendering ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("code", ["en", "ta", "te", "hi", "kn", "ml"])
def test_reasons_render_in_every_language_without_leftover_placeholders(code):
    case = Case(symptoms={"fever": True, "rash": True, "chest pain": True}, severity="severe",
                duration_hours=72, duration={"hours": 72, "n": 3, "unit": "day"}, onset="sudden", age_years=70, pregnant=None,
                conditions=["diabetes"], findings=[lab("hemoglobin", "low", name="Hemoglobin")])
    a = R.assess(case)
    texts = R.render_reasons(a, code)
    assert len(texts) >= 5
    for t in texts:
        assert "{" not in t and t.strip()
    if code != "en":
        assert sum(L.in_script(t, code, min_ratio=0.3) for t in texts) >= len(texts) - 2


def test_assessment_round_trips_through_dict():
    a = R.assess(case_from_text("I have chest pain and fever for 2 days, I am 60 years old"))
    b = R.Assessment.from_dict(json.loads(json.dumps(a.to_dict())))
    assert b.level == a.level and b.red_flags[0].id == a.red_flags[0].id and [r.code for r in b.reasons] == [r.code for r in a.reasons]


# ---- medications ------------------------------------------------------------------------------------------
def test_medication_class_detection_latin_and_native():
    assert R.medication_classes(["warfarin 5 mg", "Aspirin"]) == ["anticoagulant", "antiplatelet"]
    assert R.medication_classes(["ब्लड थिनर", "ஸ்டீராய்டு"]) == ["anticoagulant", "immunosuppressant"]
    assert R.medication_classes(["paracetamol", "vitamin d"]) == []


def test_blood_thinner_with_headache_raises_the_level_but_alone_does_nothing():
    base = dict(severity="mild", age_years=40, duration_hours=5, conditions_known=True)
    plain = lvl(symptoms=["headache"], **base)
    with_med = lvl(symptoms=["headache"], medications=["warfarin"], **base)
    assert plain.level == "Low" and with_med.level == "Medium"
    assert any(r.code == "medication" for r in with_med.reasons)
    assert lvl(symptoms=["cough"], medications=["warfarin"], **base).score == lvl(symptoms=["cough"], **base).score
    assert lvl(symptoms=["fever"], medications=["prednisolone"], **base).level == "Medium"


def test_confirmed_medication_findings_count_unconfirmed_do_not():
    base = dict(symptoms=["headache"], severity="mild", age_years=40, duration_hours=5, conditions_known=True)
    f = {"kind": "medication", "name": "Warfarin", "confirmed": True}
    assert lvl(findings=[f], **base).level == "Medium"
    assert lvl(findings=[{**f, "confirmed": False}], **base).level == "Low"
    assert "medication_classes" in R.summary_for_llm(Case(medications=["warfarin"]))
    assert "warfarin" not in json.dumps(R.summary_for_llm(Case(medications=["warfarin"])))


# ---- follow-up answers (slot modifiers) ------------------------------------------------------------------
def _bank_slots():
    bank = json.loads((R.DATA_DIR / "question_bank.json").read_text("utf-8"))
    slots = set()
    for q in bank["core"] + [q for c in bank["clusters"].values() for q in c["questions"]]:
        slots.add(q["slot"])
    return slots


def test_slot_modifiers_reference_real_question_slots_and_have_translations():
    mods = [m for m in R.load_rules()["slot_modifiers"] if "slot" in m]
    assert mods and {m["slot"] for m in mods} <= _bank_slots()
    for code in i18n.supported_codes():
        assert {m["key"] for m in mods} <= set(i18n.get_language(code).data["templates"]["context"])


def test_spreading_rash_floors_at_medium():
    base = dict(symptoms=["rash"], severity="mild", age_years=30, duration_hours=5, conditions_known=True)
    assert lvl(**base).level == "Low"
    a = lvl(context={"rash.spreading": True}, **base)
    assert a.level == "Medium" and any(r.code == "context" for r in a.reasons)
    assert lvl(context={"rash.spreading": False}, **base).level == "Low"
    assert lvl(context={"rash.spreading": True}, symptoms=["cough"], severity="mild", age_years=30, duration_hours=5,
               conditions_known=True).level == "Low"
