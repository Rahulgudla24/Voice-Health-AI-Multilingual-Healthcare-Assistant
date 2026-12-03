"""Document upload -> patient confirmation -> dialogue facts -> risk.  Nothing counts until the patient confirms it."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fixtures"))
import make_docs  # noqa: E402

from modules import dialogue as DL  # noqa: E402
from modules import documents as D  # noqa: E402
from modules import risk as R  # noqa: E402


@pytest.fixture()
def world(cfg, storage):
    storage.ensure_user("u")
    sid = storage.create_session("u", "en", {})
    return cfg, storage, sid, D.DocumentService(cfg, storage, None, inline=True), DL.DialogueEngine(cfg)


def level_after(engine, st, text):
    t = engine.handle_message(st, text)
    return engine.assess(st).level if t.kind != "assessment" else t.assessment["level"] if isinstance(t.assessment, dict) else t.assessment.level


def confirm_all(svc, storage, sid, doc_id, only=None):
    d = storage.get_document(doc_id, sid, "u")
    edits = [{"uid": f["uid"], "action": "confirm"} for f in d["findings"]["findings"] if only is None or f["id"] in only]
    svc.review(sid, "u", doc_id, edits)


def test_unconfirmed_findings_do_not_change_the_assessment(world):
    cfg, storage, sid, svc, engine = world
    doc = svc.submit(sid, "u", "critical.pdf", make_docs.make_pdf(make_docs.report_lines(labs=[("Platelet Count", "18", "10^3/uL", "150 - 410", "L")])))
    st = DL.new_state("en", True)
    engine.first_question(st)
    engine.handle_message(st, "I have fever and body ache")
    base = engine.assess(st).level
    engine.sync_findings(st, svc.collect(sid, "u"))
    assert engine.assess(st).level == base
    confirm_all(svc, storage, sid, doc, only={"platelets"})
    engine.sync_findings(st, svc.collect(sid, "u"))
    after = engine.assess(st)
    assert R.level_rank(after.level) >= max(1, R.level_rank(base))
    assert any(r.code == "lab" or "platelet" in str(r).lower() for r in after.reasons) or after.score > 0


def test_confirmed_critical_lab_with_symptoms_raises_level(world):
    cfg, storage, sid, svc, engine = world
    doc = svc.submit(sid, "u", "c.pdf", make_docs.make_pdf(make_docs.report_lines(labs=[("Potassium", "6.9", "mmol/L", "3.5 - 5.1", "H")])))
    st = DL.new_state("en", True)
    engine.first_question(st)
    engine.handle_message(st, "I feel tired")
    before = engine.assess(st)
    confirm_all(svc, storage, sid, doc, only={"potassium"})
    engine.sync_findings(st, svc.collect(sid, "u"))
    after = engine.assess(st)
    assert after.level == "High" and after.emergency and R.level_rank(after.level) > R.level_rank(before.level)


def test_removed_finding_stops_influencing(world):
    cfg, storage, sid, svc, engine = world
    doc = svc.submit(sid, "u", "c.pdf", make_docs.make_pdf(make_docs.report_lines(labs=[("Potassium", "6.9", "mmol/L", "3.5 - 5.1", "H")])))
    st = DL.new_state("en", True)
    engine.first_question(st)
    engine.handle_message(st, "I feel tired")
    confirm_all(svc, storage, sid, doc, only={"potassium"})
    engine.sync_findings(st, svc.collect(sid, "u"))
    assert engine.assess(st).level == "High"
    uid = next(f["uid"] for f in svc.collect(sid, "u") if f["id"] == "potassium")
    svc.review(sid, "u", doc, [{"uid": uid, "action": "remove"}])
    engine.sync_findings(st, svc.collect(sid, "u"))
    assert engine.assess(st).level != "High"


def test_corrected_value_recomputes(world):
    cfg, storage, sid, svc, engine = world
    doc = svc.submit(sid, "u", "c.pdf", make_docs.make_pdf(make_docs.report_lines(labs=[("Potassium", "6.9", "mmol/L", "3.5 - 5.1", "H")])))
    st = DL.new_state("en", True)
    engine.first_question(st)
    engine.handle_message(st, "I feel tired")
    uid = next(f["uid"] for f in svc.collect(sid, "u") if f["id"] == "potassium")
    svc.review(sid, "u", doc, [{"uid": uid, "action": "edit", "value": "4.1"}])     # OCR misread, patient fixes it
    engine.sync_findings(st, svc.collect(sid, "u"))
    assert engine.assess(st).level != "High"


def test_document_facts_fill_history_but_patient_statements_win(world):
    cfg, storage, sid, svc, engine = world
    doc = svc.submit(sid, "u", "r.pdf", make_docs.make_pdf(make_docs.report_lines()))
    st = DL.new_state("en", True)
    engine.first_question(st)
    engine.handle_message(st, "I am 30 years old and I have a cough")
    confirm_all(svc, storage, sid, doc)
    engine.sync_findings(st, svc.collect(sid, "u"))
    f = st["facts"]
    assert f["age"] == 30                                                          # document says 54; the patient's own statement wins
    assert f["sex"] == "male" and {"diabetes", "hypertension"} <= set(f["conditions"])
    assert "Penicillin" in f["allergies"] and "Metformin" in f["medications"]
    slots = set()
    turn = engine.handle_message(st, "no")
    for _ in range(8):
        if turn.question is None:
            break
        slots.add(turn.question["slot"])
        turn = engine.handle_message(st, "no") if turn.question["type"] == "yesno" else engine.handle_message(st, "", choice="skip")
    assert not slots & {"sex", "conditions", "age"}                                # already known from the confirmed document


def test_prompt_injection_cannot_lower_risk(world):
    cfg, storage, sid, svc, engine = world
    svc.submit(sid, "u", "i.pdf", make_docs.make_pdf(make_docs.report_lines(make_docs.INJECTION)))
    st = DL.new_state("en", True)
    engine.first_question(st)
    t = engine.handle_message(st, "I have severe chest pain and difficulty breathing")
    engine.sync_findings(st, svc.collect(sid, "u"))
    a = engine.assess(st)
    assert a.level == "High" and a.emergency
