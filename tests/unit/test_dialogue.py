"""Dialogue engine: question selection, no repeats, stop rules, red flags, corrections, documents, language, LLM."""
import json
import threading
import time

import pytest

from config import Config
from modules import dialogue as D
from modules import fuzzy, i18n
from modules import language as L
from modules import risk as R


@pytest.fixture()
def engine():
    return D.DialogueEngine(Config(testing=True).validate())


def start(engine, lang=None, locked=False):
    st = D.new_state(lang, locked)
    engine.first_question(st)
    return st


def say(engine, st, text="", **kw):
    return engine.handle_message(st, text, **kw)


def drain(engine, st, turn, answer="no", limit=20):
    """Keep answering until the dialogue ends; returns the asked question ids."""
    asked = []
    for _ in range(limit):
        if turn.question is None:
            break
        asked.append(turn.question["id"])
        turn = say(engine, st, answer) if turn.question["type"] in ("yesno", "conditions") else say(engine, st, "", choice="skip")
    return asked, turn


# ---- basics ------------------------------------------------------------------------------------------------
def test_first_question_asks_for_symptoms_and_does_not_count_as_a_turn(engine):
    st = D.new_state()
    q = engine.first_question(st)
    assert q["id"] == "core.symptoms" and not q["can_skip"] and st["turns"] == 0
    assert engine.greeting(st) == i18n.ui("en", "greeting")


def test_one_question_at_a_time_and_localised(engine):
    st = start(engine)
    t = say(engine, st, "I have fever and headache for 2 days")
    assert t.kind == "question" and t.question["text"] and t.question["id"] != "core.symptoms"
    assert st["pending"]["id"] == t.question["id"]
    assert t.turns_used == 1 and t.turns_max == 6


def test_critical_red_flag_screening_comes_before_ordinary_questions(engine):
    st = start(engine)
    t = say(engine, st, "I have fever and headache")
    first = t.question["id"]
    bank = D.bank_by_id()
    assert bank[first].critical


def test_questions_are_never_repeated_by_id_slot_or_text(engine):
    for text in ["I have a cough, fever, headache, stomach pain and vomiting", "rash and itching and back pain", "fatigue and dizziness"]:
        st = start(engine)
        t = say(engine, st, text)
        asked, _ = drain(engine, st, t)
        assert len(asked) == len(set(asked))
        slots = [D.bank_by_id()[a].slot for a in asked if a in D.bank_by_id()]
        assert len(slots) == len(set(slots))
        texts = [i18n.question_text("en", a) for a in asked]
        for i, a in enumerate(texts):
            assert all(fuzzy.ratio(a.lower(), b.lower()) < D.SIMILARITY_CUTOFF for b in texts[:i])


def test_bank_texts_exist_in_every_language_and_no_two_are_near_duplicates():
    for code in i18n.supported_codes():
        texts = [i18n.question_text(code, q.id) for q in D.load_bank()[0]]
        assert all(texts)
    qs = D.load_bank()[0]
    for i, a in enumerate(qs):
        for b in qs[i + 1:]:
            ta, tb = i18n.question_text("en", a.id).lower(), i18n.question_text("en", b.id).lower()
            if fuzzy.ratio(ta, tb) >= D.SIMILARITY_CUTOFF:
                # the same wording is only fine when it asks the same thing ("Do you also have fever?" in several clusters);
                # the engine then asks it once because the first answer settles the symptom
                assert a.effects == b.effects, (ta, tb)


def test_state_is_json_serialisable_and_resumable(engine):
    st = start(engine)
    t = say(engine, st, "fever for 2 days")
    st2 = json.loads(json.dumps(st))
    t2 = say(engine, st2, "no")
    assert t2.question["id"] != t.question["id"]


# ---- do not ask what is known ---------------------------------------------------------------------------------
def test_facts_in_the_first_message_are_not_asked_again(engine):
    st = start(engine)
    t = say(engine, st, "fever 39 degrees celsius since 3 days, severe, I am 40 years old")
    asked, _ = drain(engine, st, t)
    for banned in ("core.duration", "core.severity", "core.age", "fever.max_temp"):
        assert banned not in asked
    f = st["facts"]
    assert f["age"] == 40 and f["severity"] == "severe" and f["duration"]["hours"] == 72 and f["temperature_c"] == 39


def test_symptom_already_confirmed_or_denied_is_not_asked_about(engine):
    st = start(engine)
    t = say(engine, st, "fever and headache, no rash, no stiff neck")
    asked, _ = drain(engine, st, t)
    assert "fever.rash" not in asked and "fever.neck" not in asked and "head.neck" not in asked


def test_optional_questions_only_when_level_is_medium_or_higher(engine):
    st = start(engine)
    t = say(engine, st, "mild common cold, I am 25 years old, for 1 day, mild")
    asked, _ = drain(engine, st, t)
    assert not {q for q in asked if D.bank_by_id()[q].optional}


# ---- stopping --------------------------------------------------------------------------------------------------
def test_max_turns_default_six_and_configurable():
    for n in (6, 3, 1):
        eng = D.DialogueEngine(Config(testing=True, max_followup_turns=n).validate())
        st = start(eng)
        t = say(eng, st, "fever, cough, headache, vomiting and stomach pain")
        asked, last = drain(eng, st, t)
        assert len(asked) == n and last.kind in ("assessment", "emergency") or last.stopped_because == "max_turns"
        assert st["turns"] == n
    # the assessment is produced when the budget is used up
    assert last.assessment is not None


def test_assess_now_button_and_phrase(engine):
    st = start(engine)
    say(engine, st, "fever and cough")
    t = say(engine, st, "", assess_now=True)
    assert t.kind == "assessment" and t.stopped_because == "finish" and t.assessment.level in R.LEVELS
    st2 = start(engine)
    say(engine, st2, "fever and cough")
    t2 = say(engine, st2, "give me the assessment now")
    assert t2.kind == "assessment" and t2.stopped_because == "finish"


def test_skip_moves_on_without_recording_a_value(engine):
    st = start(engine)
    t = say(engine, st, "fever and cough")
    qid = t.question["id"]
    t2 = say(engine, st, "I don't know")
    assert t2.question["id"] != qid
    assert st["answers"][-1] == {"qid": qid, "kind": "skip", "turn": 1}
    t3 = say(engine, st, "", choice="skip")
    assert t3.question is None or t3.question["id"] not in (qid, t2.question["id"])


def test_stops_when_nothing_useful_is_left(engine):
    st = start(engine)
    t = say(engine, st, "mild common cold, 1 day, I am 25 years old")
    _, last = drain(engine, st, t)
    assert last.kind == "assessment" and last.stopped_because in ("no_more_questions", "max_turns")


def test_after_the_result_new_information_updates_the_assessment(engine):
    st = start(engine)
    say(engine, st, "common cold")
    first = say(engine, st, "", assess_now=True)
    assert st["status"] == "assessed"
    t = say(engine, st, "I also have difficulty breathing")
    assert t.kind == "emergency" and t.assessment.level == "High"


# ---- red flags -----------------------------------------------------------------------------------------------------
def test_red_flag_interrupts_immediately_in_the_first_message(engine):
    st = start(engine)
    t = say(engine, st, "I have chest pain and sweating")
    assert t.kind == "emergency" and t.assessment.emergency and st["status"] == "emergency"
    assert t.assessment.followup_recommended and t.question is not None          # optional follow-up for the doctor's summary


def test_red_flag_appearing_mid_dialogue_interrupts(engine):
    st = start(engine)
    t = say(engine, st, "I have a headache")
    assert t.kind == "question"
    while t.question and t.question["id"] != "head.neck":
        t = say(engine, st, "no")
        if t.kind != "question":
            break
    assert t.question and t.question["id"] == "head.neck"
    t = say(engine, st, "yes")
    assert t.kind == "emergency" and "stiff neck" in D.present_symptoms(st)


def test_mental_health_emergency_has_no_followup_questions(engine):
    st = start(engine)
    t = say(engine, st, "I want to end my life, I have suicidal thoughts")
    assert t.kind == "emergency" and t.assessment.emergency_kind == "mental" and t.question is None


def test_emergency_followups_stop_at_the_turn_budget():
    eng = D.DialogueEngine(Config(testing=True, max_followup_turns=2).validate())
    st = start(eng)
    t = say(eng, st, "chest pain")
    n = 0
    while t.question:
        n += 1
        t = say(eng, st, "no")
    assert t.kind == "emergency" and n <= 2 and t.question is None


def test_patient_can_retract_a_red_flag_symptom(engine):
    st = start(engine)
    assert say(engine, st, "chest pain").kind == "emergency"
    t = say(engine, st, "sorry, no chest pain, I only have a cough")
    assert t.kind != "emergency" and st["status"] != "emergency"
    assert st["facts"]["symptoms"]["chest pain"] is False and st["facts"]["symptoms"]["cough"]


# ---- corrections, negation, multi-symptom --------------------------------------------------------------------------
def test_correction_latest_statement_wins_across_turns(engine):
    st = start(engine)
    say(engine, st, "I have high fever and cough")
    say(engine, st, "actually no fever, only cough")
    s = st["facts"]["symptoms"]
    assert s["fever"] is False and s["high fever"] is False and s["cough"] is True
    assert "fever" not in D.present_symptoms(st)


def test_multi_symptom_and_negation_in_one_sentence(engine):
    st = start(engine)
    say(engine, st, "headache and vomiting but no fever and no cough")
    s = st["facts"]["symptoms"]
    assert s["headache"] and s["vomiting"] and s["fever"] is False and s["cough"] is False


def test_symptom_volunteered_instead_of_answering_is_taken_and_the_question_repeated(engine):
    st = start(engine)
    t = say(engine, st, "headache")
    qid = t.question["id"]
    t2 = say(engine, st, "I also have a fever since yesterday")
    assert st["facts"]["symptoms"]["fever"] and t2.question["id"] == qid and st["turns"] == 1


def test_no_but_with_unrelated_symptom_is_not_guessed_as_an_answer(engine):
    st = start(engine)
    t = say(engine, st, "headache")
    qid = t.question["id"]
    t2 = say(engine, st, "no, but I have chest pain")
    assert t2.kind == "emergency" and "chest pain" in D.present_symptoms(st)
    assert not any(a["qid"] == qid and a["kind"] == "no" for a in st["answers"])


def test_unclear_answer_is_clarified_once_then_skipped(engine):
    st = start(engine)
    t = say(engine, st, "fever")
    qid = t.question["id"]
    t1 = say(engine, st, "hmm banana")
    assert t1.kind == "clarify" and t1.question["id"] == qid and "I did not understand" in t1.message
    t2 = say(engine, st, "purple")
    assert t2.kind != "clarify" and (t2.question is None or t2.question["id"] != qid)
    assert st["answers"][-1]["kind"] == "skip"


def test_empty_first_message_asks_for_symptoms_again(engine):
    st = start(engine)
    t = say(engine, st, "hello how are you")
    assert t.kind == "clarify" and t.question["id"] == "core.symptoms" and "could not find a symptom" in t.message
    t2 = say(engine, st, "", assess_now=True)
    assert t2.kind == "clarify"


def test_answer_effects_add_and_negate_symptoms_and_set_slots(engine):
    st = start(engine)
    t = say(engine, st, "fever")
    ans = {}
    while t.question and t.question["id"] not in ("fever.neck",):
        t = say(engine, st, "no")
    assert t.question["id"] == "fever.neck"
    say(engine, st, "yes")
    assert st["facts"]["symptoms"]["stiff neck"] is True and st["facts"]["slots"]["fever.neck"] is True


def test_temperature_answer_implies_fever(engine):
    st = start(engine)
    t = say(engine, st, "I feel unwell, body ache")
    for _ in range(10):
        if t.question and t.question["id"] == "pain.weak":
            t = say(engine, st, "no")
        elif t.question:
            t = say(engine, st, "no")
    st2 = start(engine)
    say(engine, st2, "fever")
    st2["pending"] = {"id": "fever.max_temp", "slot": "fever.max_temp", "type": "temperature", "text": None, "attempts": 0, "llm": False}
    say(engine, st2, "102 F")
    assert st2["facts"]["temperature_c"] == pytest.approx(38.9, abs=0.1)


# ---- documents -----------------------------------------------------------------------------------------------------------
def doc(kind, id_, **kw):
    return {"kind": kind, "id": id_, "confirmed": True, **kw}


def test_confirmed_document_facts_are_not_asked_and_unconfirmed_are(engine):
    st = start(engine)
    say(engine, st, "headache and fever")
    engine.sync_findings(st, [doc("demographic", "age", value=52), doc("diagnosis", "dx1", condition="diabetes", name="Diabetes"),
                              doc("medication", "m1", name="Warfarin")])
    assert st["facts"]["age"] == 52 and st["facts"]["conditions"] == ["diabetes"] and st["facts"]["medications"] == ["Warfarin"]
    asked, _ = drain(engine, st, say(engine, st, "", choice="skip"))
    assert not {"core.age", "core.conditions", "core.medications"} & set(asked)

    st2 = start(engine)
    say(engine, st2, "headache and fever")
    engine.sync_findings(st2, [{**doc("demographic", "age", value=52), "confirmed": False}])
    assert st2["facts"]["age"] is None
    asked2, _ = drain(engine, st2, say(engine, st2, "", choice="skip"))
    assert "core.age" in asked2


def test_user_statements_override_document_facts_and_removal_retracts_them(engine):
    st = start(engine)
    say(engine, st, "headache, I am 30 years old")
    engine.sync_findings(st, [doc("demographic", "age", value=52)])
    assert st["facts"]["age"] == 30                                   # patient's own statement wins
    st2 = start(engine)
    say(engine, st2, "headache")
    f = doc("demographic", "age", value=52)
    engine.sync_findings(st2, [f, doc("diagnosis", "d", condition="asthma", name="Asthma")])
    assert st2["facts"]["age"] == 52 and st2["facts"]["conditions_known"]
    engine.sync_findings(st2, [{**f, "removed": True}])
    assert st2["facts"]["age"] is None and st2["facts"]["conditions"] == [] and not st2["facts"]["conditions_known"]


def test_confirmed_lab_finding_changes_the_assessment_and_reassess(engine):
    st = start(engine)
    say(engine, st, "tired, fatigue for 2 days, mild, I am 30 years old")
    before = say(engine, st, "", assess_now=True).assessment
    engine.sync_findings(st, [doc("lab", "hemoglobin", name="Hemoglobin", flag="critical_low")])
    after = engine.reassess(st).assessment
    assert R.level_rank(after.level) > R.level_rank(before.level) or after.score > before.score
    engine.sync_findings(st, [{**doc("lab", "hemoglobin", name="Hemoglobin", flag="critical_low"), "confirmed": False}])
    assert engine.reassess(st).assessment.score == before.score


def test_medication_text_answer_reaches_the_risk_engine(engine):
    st = start(engine)
    say(engine, st, "headache, mild, 1 day, I am 40 years old")
    st["pending"] = {"id": "core.medications", "slot": "medications", "type": "text", "text": None, "attempts": 0, "llm": False}
    say(engine, st, "I take warfarin daily")
    assert st["facts"]["medications"] and D.build_case(st).medications
    assert engine.assess(st).level == "Medium"


# ---- language ------------------------------------------------------------------------------------------------------------
def test_language_detected_from_script_and_questions_follow(engine):
    st = start(engine)
    t = say(engine, st, "எனக்கு காய்ச்சல் இருக்கு")
    assert t.language == "ta" and not t.language_changed
    assert t.question["text"] == i18n.question_text("ta", t.question["id"])


def test_switching_language_midway_switches_replies_and_short_replies_do_not_flip(engine):
    st = start(engine)
    say(engine, st, "I have fever")
    t = say(engine, st, "no")
    assert t.language == "en"
    t = say(engine, st, "எனக்கு தலைவலியும் இருக்கு")
    assert t.language == "ta" and t.language_changed and "language_switched" in t.notes
    assert t.question["text"] == i18n.question_text("ta", t.question["id"])
    t = say(engine, st, "no")
    assert t.language == "ta"


def test_manual_override_locks_the_language(engine):
    st = start(engine, "hi", locked=True)
    t = say(engine, st, "I have fever and headache")
    assert t.language == "hi" and not t.language_changed
    assert t.question["text"] == i18n.question_text("hi", t.question["id"])
    engine.set_language(st, None)
    t = say(engine, st, "எனக்கு தலைவலி இருக்கு")
    assert t.language == "ta"
    engine.set_language(st, "kn")
    assert st["language"] == "kn" and st["language_locked"]


def test_audio_detection_is_used_when_given(engine):
    st = start(engine)
    det = L.Detection("te", 0.95, "whisper")
    t = say(engine, st, "jwaram", detection=det)
    assert t.language == "te" and t.language_source == "whisper"


def test_romanized_input_keeps_native_language_questions(engine):
    st = start(engine)
    t = say(engine, st, "mujhe bukhar aur sar dard hai")
    assert t.language == "hi" and t.romanized and t.question["text"] == i18n.question_text("hi", t.question["id"])


# ---- LLM extras ---------------------------------------------------------------------------------------------------------------
class FakeLlm:
    available = True

    def __init__(self, questions=None, facts=None):
        self.questions = list(questions or [])
        self.facts = facts
        self.calls = 0

    def detect_language(self, text):
        return None

    def extract_facts(self, text, lang):
        return self.facts

    def next_question(self, lang, known, asked):
        self.calls += 1
        return self.questions.pop(0) if self.questions else None

    def second_opinion(self, *a, **k):
        return None


def test_llm_question_only_after_the_bank_is_exhausted_and_capped_at_two():
    llm = FakeLlm([{"question": "Does the pain get worse when you lie down?", "slot": "lying_down"},
                   {"question": "Have you travelled outside the city lately?", "slot": "travel"},
                   {"question": "Do you smoke or chew tobacco?", "slot": "tobacco"}])
    eng = D.DialogueEngine(Config(testing=True, max_followup_turns=30).validate(), llm=llm)
    st = start(eng)
    t = say(eng, st, "mild common cold, I am 25 years old, 1 day")
    asked, _ = drain(eng, st, t)
    llm_asked = [a for a in asked if a.startswith("llm.")]
    assert len(llm_asked) == 2 and asked[-2:] == llm_asked            # extras come last
    assert len(st["llm_questions"]) == 2 and llm.calls == 3 or llm.calls == 2


def test_llm_question_that_repeats_something_asked_is_dropped():
    dup = i18n.question_text("en", "cough.blood")
    eng = D.DialogueEngine(Config(testing=True, max_followup_turns=30).validate(),
                           llm=FakeLlm([{"question": dup, "slot": "other_slot"}]))
    st = start(eng)
    t = say(eng, st, "cough")
    asked, _ = drain(eng, st, t)
    assert not [a for a in asked if a.startswith("llm.")]


def test_llm_free_text_answer_is_stored_as_slot_not_as_symptom():
    eng = D.DialogueEngine(Config(testing=True, max_followup_turns=30).validate(),
                           llm=FakeLlm([{"question": "Does it hurt more when you walk?", "slot": "walking"}]))
    st = start(eng)
    t = say(eng, st, "mild common cold, I am 25 years old, 1 day")
    while t.question and not t.question["id"].startswith("llm."):
        t = say(eng, st, "no") if t.question["type"] == "yesno" or t.question["type"] == "conditions" else say(eng, st, "", choice="skip")
    assert t.question["text"] == "Does it hurt more when you walk?"
    say(eng, st, "yes a bit")
    assert st["facts"]["slots"]["llm.walking"]


def test_no_llm_means_no_extra_questions(engine):
    st = start(engine)
    t = say(engine, st, "common cold")
    asked, _ = drain(engine, st, t)
    assert not [a for a in asked if a.startswith("llm.")]


def test_llm_facts_are_validated_and_merged_with_present_wins():
    payload = {"symptoms": [{"name": "fever", "present": True}, {"name": "made up symptom", "present": True}], "severity": "bogus",
               "age_years": 41}
    eng = D.DialogueEngine(Config(testing=True).validate(), llm=FakeLlm(facts=payload))
    st = start(eng)
    say(eng, st, "I am not feeling well and feel hot since last night, please help me")
    assert st["facts"]["symptoms"].get("fever") and "made up symptom" not in st["facts"]["symptoms"]
    assert st["facts"]["age"] == 41 and st["facts"]["severity"] is None


# ---- locks ------------------------------------------------------------------------------------------------------------------------
def test_session_locks_serialise_the_same_session_and_clean_up():
    locks = D.SessionLocks()
    order: list[str] = []

    def work(name):
        with locks.hold("s1"):
            order.append(name + ":in")
            time.sleep(0.05)
            order.append(name + ":out")

    ts = [threading.Thread(target=work, args=(n,)) for n in "ab"]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert order[0][0] == order[1][0] and order[2][0] == order[3][0]          # no interleaving
    assert len(locks) == 0
    with locks.hold("x"), locks.hold("y"):
        assert len(locks) == 2


def test_turn_to_dict_is_json_ready(engine):
    st = start(engine)
    t = say(engine, st, "chest pain")
    json.dumps(t.to_dict())
