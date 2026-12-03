"""Context-aware dialogue: one question at a time, never repeated, stops early, red flags interrupt.

The *state* is a plain JSON-serialisable dict (stored encrypted by :mod:`modules.storage`).  The engine
is stateless: ``DialogueEngine.handle_message(state, text, ...)`` mutates ``state`` and returns a
:class:`Turn` describing what to show next.  Question texts are static, vetted and localised
(``data/languages/<code>.json`` -> ``questions``); which questions exist and when they apply is data
(``data/question_bank.json``).  The optional LLM may add at most two extra questions and may help
extract facts, but every fact it returns is validated against the closed vocabulary.

Safety rules implemented here:
* red flags are evaluated after *every* message and interrupt the question flow immediately;
* a symptom the patient denies is stored as ``False`` (never silently dropped) and the latest
  statement wins, so corrections ("sorry, no fever, only cough") work;
* nothing is asked twice -- not by id, not by slot, not by effect (a question about a symptom the
  patient has already confirmed or denied is skipped), and LLM questions are fuzzy-matched against
  everything already asked;
* facts that confirmed documents already provide are not asked for again.
"""
from __future__ import annotations

import copy
import json
import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterator

from config import DATA_DIR, Config
from modules import extraction as X
from modules import fuzzy, i18n
from modules import language as L
from modules import risk as R
from modules.security import clean_text

log = logging.getLogger(__name__)

STATE_VERSION = 1
SIMILARITY_CUTOFF = 85.0            # question texts at least this similar are "the same question"
MAX_LLM_QUESTIONS = 2
TOP_LEVEL_FACTS = {"age", "sex", "pregnant", "severity", "onset", "temperature_c", "duration"}
FEVER_C = 38.0


# ---------------------------------------------------------------------------
# Question bank
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Question:
    id: str
    slot: str
    type: str
    priority: int
    critical: bool = False
    optional: bool = False
    when: dict[str, Any] | None = None
    effects: dict[str, Any] = field(default_factory=dict)
    fills: str | None = None
    cluster: str | None = None


@lru_cache(maxsize=1)
def load_bank() -> tuple[tuple[Question, ...], dict[str, tuple[str, ...]]]:
    """(all questions, cluster -> trigger symptoms)."""
    raw = json.loads((DATA_DIR / "question_bank.json").read_text("utf-8"))
    out: list[Question] = []
    triggers: dict[str, tuple[str, ...]] = {}

    def add(q: dict[str, Any], cluster: str | None) -> None:
        out.append(Question(q["id"], q["slot"], q["type"], q["priority"], bool(q.get("critical")), bool(q.get("optional")),
                            q.get("when"), q.get("effects") or {}, q.get("fills"), cluster))

    for q in raw["core"]:
        add(q, None)
    for name, cluster in raw["clusters"].items():
        triggers[name] = tuple(cluster["triggers"])
        for q in cluster["questions"]:
            add(q, name)
    return tuple(out), triggers


def bank_by_id() -> dict[str, Question]:
    return {q.id: q for q in load_bank()[0]}


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
def new_state(language: str | None = None, locked: bool = False) -> dict[str, Any]:
    """Fresh session state.  ``locked`` = the patient picked the language manually."""
    lang = i18n.normalize_language(language) if language else "en"
    return {
        "v": STATE_VERSION,
        "language": lang, "romanized": False, "language_locked": bool(locked and language), "language_detected": bool(locked and language),
        "facts": {
            "symptoms": {}, "duration": None, "severity": None, "onset": None, "age": None, "sex": None, "pregnant": None,
            "conditions": [], "conditions_known": False, "medications": [], "medications_known": False,
            "allergies": [], "allergies_known": False, "temperature_c": None, "third_person": False, "slots": {},
        },
        "sources": {},              # fact -> "user" | "document"
        "findings": [],             # document findings (confirmed ones are used)
        "asked": [], "asked_slots": [], "llm_questions": [], "answers": [],
        "turns": 0,                 # follow-up questions asked so far (core.symptoms is free)
        "pending": None,            # {"id","slot","type","text","attempts","llm"}
        "status": "collecting",     # collecting | assessed | emergency
        "assessment": None,
        "empty_replies": 0,
        "emergency_notified": False,
    }


def present_symptoms(state: dict[str, Any]) -> list[str]:
    return [s for s, v in state["facts"]["symptoms"].items() if v]


def build_case(state: dict[str, Any]) -> R.Case:
    """Risk-engine input from the session facts (+ confirmed document findings)."""
    f = state["facts"]
    dur = f["duration"]
    return R.Case(
        symptoms=dict(f["symptoms"]), severity=f["severity"], duration_hours=(dur or {}).get("hours"), duration=dict(dur) if dur else None,
        onset=f["onset"], age_years=f["age"], sex=f["sex"], pregnant=f["pregnant"], conditions=list(f["conditions"]),
        conditions_known=bool(f["conditions_known"] or f["conditions"]), context=dict(f["slots"]),
        medications=list(f["medications"]), temperature_c=f["temperature_c"],
        findings=[x for x in state["findings"] if x.get("confirmed") and not x.get("removed")],
    )


def _is_known(f: dict[str, Any], name: str) -> bool:
    if name == "symptoms":
        return any(f["symptoms"].values())
    if name in ("conditions", "medications", "allergies"):
        return bool(f[f"{name}_known"] or f[name])
    if name in f and name != "slots":
        return f[name] is not None
    return name in f["slots"]


def _when_ok(q: Question, f: dict[str, Any]) -> bool:
    w = q.when
    if not w:
        return True
    present = {s for s, v in f["symptoms"].items() if v}
    if "any_symptom" in w and not present & set(w["any_symptom"]):
        return False
    if "slot_unknown" in w and any(_is_known(f, s) for s in w["slot_unknown"]):
        return False
    for slot, want in (w.get("slot_eq") or {}).items():
        if f.get(slot, f["slots"].get(slot)) != want:
            return False
    if "age_between" in w and f["age"] is not None:
        lo, hi = w["age_between"]
        if not lo <= f["age"] <= hi:
            return False
    return True


def _effect_symptoms(q: Question) -> set[str]:
    out: set[str] = set()
    for eff in q.effects.values():
        out |= set(eff.get("add_symptoms", [])) | set(eff.get("negate_symptoms", []))
    return out


# ---------------------------------------------------------------------------
# Result of one turn
# ---------------------------------------------------------------------------
@dataclass
class Turn:
    """What the UI should show next.

    ``kind``: ``question`` | ``assessment`` | ``emergency`` | ``clarify``.  An ``emergency`` turn may
    also carry a ``question`` (follow-up mode for flags that allow it).
    """

    kind: str
    language: str
    romanized: bool = False
    language_changed: bool = False
    language_confidence: float = 0.0
    language_source: str = "none"
    question: dict[str, Any] | None = None
    assessment: R.Assessment | None = None
    notes: list[str] = field(default_factory=list)       # note codes, rendered by the UI/guidance layer
    message: str = ""                                    # localised clarification text, if any
    turns_used: int = 0
    turns_max: int = 0
    stopped_because: str | None = None                   # finish | max_turns | no_more_questions | skipped

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "language": {"code": self.language, "romanized": self.romanized, "changed": self.language_changed,
                                            "confidence": round(self.language_confidence, 2), "source": self.language_source},
            "question": self.question, "assessment": self.assessment.to_dict() if self.assessment else None,
            "notes": self.notes, "message": self.message, "turns": {"used": self.turns_used, "max": self.turns_max},
            "stopped_because": self.stopped_because,
        }


# ---------------------------------------------------------------------------
# Locks
# ---------------------------------------------------------------------------
class SessionLocks:
    """One lock per session id so that two requests for the same consultation never interleave."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, list[Any]] = {}      # id -> [lock, users]

    @contextmanager
    def hold(self, session_id: str) -> Iterator[None]:
        with self._guard:
            entry = self._locks.setdefault(session_id, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self._guard:
                entry[1] -= 1
                if entry[1] == 0:
                    self._locks.pop(session_id, None)

    def __len__(self) -> int:
        return len(self._locks)


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------
class DialogueEngine:
    """Turn-by-turn conversation logic (no I/O besides the optional LLM)."""

    def __init__(self, cfg: Config, llm: Any = None) -> None:
        self.cfg = cfg
        self.llm = llm

    # -- helpers ---------------------------------------------------------------------------
    @property
    def _llm_ok(self) -> bool:
        return bool(self.llm is not None and getattr(self.llm, "available", False))

    @property
    def max_turns(self) -> int:
        return max(1, int(self.cfg.max_followup_turns))

    def greeting(self, state: dict[str, Any]) -> str:
        return i18n.ui(state["language"], "greeting")

    def first_question(self, state: dict[str, Any]) -> dict[str, Any]:
        """The opening question (ask for symptoms)."""
        q = bank_by_id()["core.symptoms"]
        self._set_pending(state, q)
        return self._render_question(state)

    def current_question(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """The pending question rendered in the session's current language (``None`` if nothing is pending)."""
        return self._render_question(state) if state.get("pending") else None

    # -- language --------------------------------------------------------------------------
    def _resolve_language(self, state: dict[str, Any], text: str, detection: L.Detection | None) -> tuple[bool, L.Detection]:
        llm_detect = self.llm.detect_language if self._llm_ok else None
        det = detection or L.detect_text_language(text, llm_detect=llm_detect)
        # a very short reply ("2", "yes") says nothing about language; keep the session language
        current = state["language"] if state["language_detected"] else None
        lang, rom, changed = L.resolve_language(current, state["romanized"], state["language_locked"], det)
        state["language"], state["romanized"] = lang, rom
        state["language_detected"] = state["language_detected"] or det.code is not None
        return changed, det

    def set_language(self, state: dict[str, Any], code: str | None) -> None:
        """Manual override (``None`` = back to automatic)."""
        if code and i18n.is_supported(code):
            state["language"], state["language_locked"], state["language_detected"], state["romanized"] = code, True, True, False
        else:
            state["language_locked"] = False

    # -- extraction ------------------------------------------------------------------------
    def _extract(self, state: dict[str, Any], text: str) -> X.Extraction:
        lang, rom = state["language"], state["romanized"]
        ex = X.extract(text, lang, rom)
        if self._llm_ok and len(L.words(text)) >= 4:
            ex = X.merge_extractions(ex, X.extraction_from_llm(self.llm.extract_facts(text, lang)))
        return ex

    @staticmethod
    def _set_fact(state: dict[str, Any], name: str, value: Any, source: str = "user") -> None:
        state["facts"][name] = value
        state["sources"][name] = source

    def _apply_extraction(self, state: dict[str, Any], ex: X.Extraction) -> bool:
        """Merge an utterance into the facts (latest statement wins).  Returns True if anything was learned."""
        f = state["facts"]
        learned = bool(ex.symptoms)
        for name, present in ex.symptoms.items():
            f["symptoms"][name] = bool(present)
            if not present:                                   # "no fever" also retracts an earlier "high fever"
                for specific, base in X.IMPLIES.items():
                    if base == name and f["symptoms"].get(specific):
                        f["symptoms"][specific] = False
        if ex.temperature_c is not None:
            self._set_fact(state, "temperature_c", ex.temperature_c)
            if ex.temperature_c >= FEVER_C and f["symptoms"].get("fever") is not False:
                f["symptoms"]["fever"] = True
            learned = True
        if ex.duration is not None:
            self._set_fact(state, "duration", ex.duration.to_dict())
            learned = True
        for name in ("severity", "onset", "age", "sex"):
            value = getattr(ex, name)
            if value is not None:
                self._set_fact(state, name, value)
                learned = True
        if ex.pregnant is not None:
            self._set_fact(state, "pregnant", ex.pregnant)
            if ex.pregnant:
                self._set_fact(state, "sex", "female")
            learned = True
        if ex.conditions:
            f["conditions"] = sorted(set(f["conditions"]) | set(ex.conditions))
            f["conditions_known"] = True
            learned = True
        if ex.third_person:
            f["third_person"] = True
        return learned

    # -- documents -------------------------------------------------------------------------
    @staticmethod
    def _doc_known(state: dict[str, Any], name: str) -> None:
        if not state["facts"][f"{name}_known"]:
            state["facts"][f"{name}_known"] = True
            state["sources"][f"{name}_known"] = "document"

    def sync_findings(self, state: dict[str, Any], findings: list[dict[str, Any]]) -> None:
        """Replace the session's findings and let *confirmed* ones fill facts the patient has not stated.

        Patient statements always win over documents.  Previously document-derived facts are
        recomputed, so removing or un-confirming a finding removes what it provided.
        """
        state["findings"] = copy.deepcopy(findings)
        f, src = state["facts"], state["sources"]
        for name in ("age", "sex"):
            if src.get(name) == "document":
                f[name], src[name] = None, None
                src.pop(name, None)
        for name in ("conditions", "medications", "allergies"):
            f[name] = [x for x in f[name] if src.get(f"{name}:{x}") != "document"]
            for key in [k for k, v in src.items() if k.startswith(f"{name}:") and v == "document"]:
                src.pop(key)
            if src.get(f"{name}_known") == "document":
                f[f"{name}_known"] = False
                src.pop(f"{name}_known")
        for fd in findings:
            if not fd.get("confirmed") or fd.get("removed"):
                continue
            kind, fid = fd.get("kind"), fd.get("id")
            if kind == "demographic" and fid in ("age", "sex") and f[fid] is None and fd.get("value") is not None:
                f[fid], src[fid] = fd["value"], "document"
            elif kind == "diagnosis" and fd.get("condition"):
                if fd["condition"] not in f["conditions"]:
                    f["conditions"].append(fd["condition"])
                    src[f"conditions:{fd['condition']}"] = "document"
                self._doc_known(state, "conditions")
            elif kind == "medication" and fd.get("name"):
                if fd["name"] not in f["medications"]:
                    f["medications"].append(fd["name"])
                    src[f"medications:{fd['name']}"] = "document"
                self._doc_known(state, "medications")
            elif kind == "allergy" and fd.get("name"):
                if fd["name"] not in f["allergies"]:
                    f["allergies"].append(fd["name"])
                    src[f"allergies:{fd['name']}"] = "document"
                self._doc_known(state, "allergies")
        f["conditions"] = sorted(set(f["conditions"]))

    # -- questions -------------------------------------------------------------------------
    def _question_known(self, q: Question, f: dict[str, Any]) -> bool:
        if _is_known(f, q.slot) or (q.fills and _is_known(f, q.fills)):
            return True
        effects = _effect_symptoms(q)
        return bool(effects) and effects <= set(f["symptoms"])      # every symptom it asks about is already confirmed/denied

    def _asked_texts(self, state: dict[str, Any], lang: str) -> list[str]:
        texts = [i18n.question_text(lang, qid) for qid in state["asked"] if qid in bank_by_id()]
        texts += [q["text"] for q in state["llm_questions"]]
        return [t for t in texts if t]

    def candidates(self, state: dict[str, Any], provisional: str) -> list[Question]:
        """Eligible bank questions in the order they should be asked."""
        f, lang = state["facts"], state["language"]
        questions, triggers = load_bank()
        present = set(present_symptoms(state))
        active = {name for name, trig in triggers.items() if present & set(trig)}
        asked_texts = self._asked_texts(state, lang)
        out: list[Question] = []
        for q in questions:
            if q.id in state["asked"] or q.slot in state["asked_slots"] or q.id == "core.symptoms":
                continue
            if q.cluster and q.cluster not in active:
                continue
            if q.optional and R.level_rank(provisional) < 1:
                continue
            if not _when_ok(q, f) or self._question_known(q, f):
                continue
            text = i18n.question_text(lang, q.id)
            if any(fuzzy.ratio(text.lower(), t.lower()) >= SIMILARITY_CUTOFF for t in asked_texts):
                continue
            out.append(q)
        out.sort(key=lambda q: (not q.critical, q.optional, q.priority))
        return out

    def _set_pending(self, state: dict[str, Any], q: Question, *, text: str | None = None, llm: bool = False) -> None:
        state["pending"] = {"id": q.id, "slot": q.slot, "type": q.type, "text": text, "attempts": 0, "llm": llm}
        if q.id not in state["asked"]:
            state["asked"].append(q.id)
        if q.slot not in state["asked_slots"]:
            state["asked_slots"].append(q.slot)
        if q.id != "core.symptoms":
            state["turns"] += 1

    def _llm_question(self, state: dict[str, Any]) -> dict[str, Any] | None:
        if not self._llm_ok or len(state["llm_questions"]) >= MAX_LLM_QUESTIONS:
            return None
        f = state["facts"]
        known = {"symptoms": present_symptoms(state), "denied": [s for s, v in f["symptoms"].items() if not v],
                 "severity": f["severity"], "duration_hours": (f["duration"] or {}).get("hours"), "onset": f["onset"],
                 "age_group": R.age_group(f["age"]), "conditions": f["conditions"], "slots": f["slots"]}
        asked = self._asked_texts(state, state["language"])
        got = self.llm.next_question(state["language"], known, asked)
        if not got:
            return None
        text, slot = got["question"], got["slot"]
        if slot in state["asked_slots"] or f"llm.{slot}" in state["asked_slots"]:
            return None
        if any(fuzzy.ratio(text.lower(), t.lower()) >= SIMILARITY_CUTOFF - 10 for t in asked):
            log.info("llm question dropped as a near-duplicate")
            return None
        return {"text": text, "slot": f"llm.{slot}"}

    def _render_question(self, state: dict[str, Any]) -> dict[str, Any]:
        p, lang = state["pending"], state["language"]
        text = p.get("text") or i18n.question_text(lang, p["id"])
        qtype = p["type"]
        if qtype == "yesno":
            replies = [("yes", i18n.ui(lang, "yes")), ("no", i18n.ui(lang, "no")), ("skip", i18n.ui(lang, "dont_know"))]
        elif qtype == "severity":
            replies = [(v, i18n.ui(lang, v)) for v in ("mild", "moderate", "severe")]
        elif qtype == "sex":
            replies = [("male", i18n.ui(lang, "male")), ("female", i18n.ui(lang, "female"))]
        elif qtype == "conditions":
            replies = [("no", i18n.ui(lang, "no"))]
        else:
            replies = []
        return {"id": p["id"], "slot": p["slot"], "type": qtype, "text": text,
                "quick_replies": [{"choice": c, "label": lbl} for c, lbl in replies], "can_skip": p["id"] != "core.symptoms"}

    # -- answers ---------------------------------------------------------------------------
    @staticmethod
    def _answer_from_choice(pending: dict[str, Any], choice: str) -> X.Answer:
        qtype = pending["type"]
        if choice in ("skip", "finish"):
            return X.Answer(choice)
        if qtype == "yesno" and choice in ("yes", "no"):
            return X.Answer(choice)
        if qtype == "severity" and choice in X.SEVERITY_ORDER:
            return X.Answer("value", choice)
        if qtype == "sex" and choice in ("male", "female"):
            return X.Answer("value", choice)
        if qtype == "conditions" and choice == "no":
            return X.Answer("none", [])
        return X.Answer("unclear")

    def _apply_answer(self, state: dict[str, Any], ans: X.Answer, raw: str) -> None:
        p, f = state["pending"], state["facts"]
        q = bank_by_id().get(p["id"])
        qtype, slot = p["type"], p["slot"]
        record: dict[str, Any] = {"qid": p["id"], "kind": ans.kind, "turn": state["turns"]}
        if ans.kind in ("yes", "no"):
            f["slots"][slot] = ans.kind == "yes"
            eff = (q.effects.get(ans.kind) if q else None) or {}
            for s in eff.get("add_symptoms", []):
                f["symptoms"][s] = True
            for s in eff.get("negate_symptoms", []):
                f["symptoms"][s] = False
            for key, value in (eff.get("set") or {}).items():
                if key in TOP_LEVEL_FACTS:
                    self._set_fact(state, key, value)
                else:
                    f["slots"][key] = value
            record["value"] = ans.kind
        elif ans.kind == "none":
            if qtype == "conditions":
                f["conditions_known"] = True
            elif slot in ("medications", "allergies"):
                f[f"{slot}_known"] = True
            else:
                f["slots"][slot] = ""
            record["value"] = "none"
        elif ans.kind == "value":
            v = ans.value
            if slot == "symptoms":
                pass                                                      # handled by extraction of the same text
            elif qtype == "severity":
                self._set_fact(state, "severity", v)
            elif qtype == "duration":
                self._set_fact(state, "duration", v.to_dict())
            elif qtype == "age":
                self._set_fact(state, "age", v)
            elif qtype == "sex":
                self._set_fact(state, "sex", v)
            elif qtype == "temperature":
                self._set_fact(state, "temperature_c", v)
                if v >= FEVER_C and f["symptoms"].get("fever") is not False:
                    f["symptoms"]["fever"] = True
            elif qtype == "conditions":
                f["conditions"] = sorted(set(f["conditions"]) | set(v))
                f["conditions_known"] = True
            elif slot in ("medications", "allergies"):
                f[slot] = f[slot] + [clean_text(v, 200)]
                f[f"{slot}_known"] = True
            elif qtype == "number":
                f["slots"][slot] = v
            else:
                f["slots"][slot] = clean_text(v, 200)
            record["value"] = v.to_dict() if hasattr(v, "to_dict") else (v if isinstance(v, (int, float, str)) else "ok")
        state["answers"].append(record)

    # -- turn ------------------------------------------------------------------------------
    def handle_message(self, state: dict[str, Any], text: str, *, detection: L.Detection | None = None,
                       choice: str | None = None, assess_now: bool = False) -> Turn:
        """Process one patient message (typed, transcribed, or a quick-reply ``choice``)."""
        text = clean_text(text, self.cfg.max_text_chars)
        notes: list[str] = []
        changed, det = (False, L.Detection(None, 0.0, "none"))
        if text and not choice:
            changed, det = self._resolve_language(state, text, detection)
            if changed:
                notes.append("language_switched")

        pending = state["pending"]
        ans: X.Answer | None = None
        if assess_now:
            ans = X.Answer("finish")
        elif choice and pending:
            ans = self._answer_from_choice(pending, choice)
        elif pending and text:
            ans = X.parse_answer(pending["type"], text, state["language"], state["romanized"])

        learned = False
        if text and not choice:
            ex = self._extract(state, text)
            learned = self._apply_extraction(state, ex)
            if ans is not None and ans.kind in ("yes", "no") and ex.symptoms and pending:
                q = bank_by_id().get(pending["id"])
                if not (q and set(ex.symptoms) & _effect_symptoms(q)):
                    ans = X.Answer("unclear")          # "no, but I also have chest pain": do not guess what the "no" answers

        if ans is not None and ans.kind == "finish":
            return self._finish(state, notes, det, changed, "finish")

        if pending and ans is not None:
            if ans.kind == "unclear":
                pending["attempts"] += 1
                if learned:                                           # volunteered info instead of an answer: take it, re-ask
                    pending["attempts"] = 0
                    return self._next(state, notes, det, changed, reask=True)
                if pending["attempts"] >= 2:
                    state["answers"].append({"qid": pending["id"], "kind": "skip", "turn": state["turns"]})
                    state["pending"] = None
                else:
                    msg = i18n.template(state["language"], "clarify_answer", skip=i18n.ui(state["language"], "dont_know"))
                    return self._turn(state, "clarify", det, changed, notes, question=self._render_question(state), message=msg)
            elif ans.kind == "skip":
                state["answers"].append({"qid": pending["id"], "kind": "skip", "turn": state["turns"]})
                state["pending"] = None
            else:
                self._apply_answer(state, ans, text)
                state["pending"] = None
        elif pending and not text:
            return self._next(state, notes, det, changed, reask=True)

        return self._next(state, notes, det, changed)

    # -- control flow ------------------------------------------------------------------------
    def _turn(self, state: dict[str, Any], kind: str, det: L.Detection | None, changed: bool, notes: list[str], **kw: Any) -> Turn:
        d = det or L.Detection(None, 0.0, "none")
        return Turn(kind, state["language"], state["romanized"], changed, d.confidence, d.source, notes=notes,
                    turns_used=state["turns"], turns_max=self.max_turns, **kw)

    def assess(self, state: dict[str, Any], *, use_llm: bool = True) -> R.Assessment:
        a = R.assess(build_case(state), llm=self.llm if use_llm else None)
        state["assessment"] = a.to_dict()
        return a

    def _finish(self, state: dict[str, Any], notes: list[str], det: L.Detection | None, changed: bool, why: str) -> Turn:
        state["pending"] = None
        if not present_symptoms(state) and not any(f.get("confirmed") for f in state["findings"]):
            q = bank_by_id()["core.symptoms"]
            self._set_pending(state, q)
            return self._turn(state, "clarify", det, changed, notes, question=self._render_question(state),
                              message=i18n.template(state["language"], "clarify_no_symptom"))
        a = self.assess(state)
        state["status"] = "emergency" if a.emergency else "assessed"
        return self._turn(state, "emergency" if a.emergency else "assessment", det, changed, notes, assessment=a, stopped_because=why)

    def _next(self, state: dict[str, Any], notes: list[str], det: L.Detection | None, changed: bool, reask: bool = False) -> Turn:
        """Decide: emergency interrupt, re-ask, next question, or final assessment."""
        if not present_symptoms(state):
            state["empty_replies"] += 1
            self._set_pending_core_symptoms(state)
            return self._turn(state, "clarify", det, changed, notes, question=self._render_question(state),
                              message=i18n.template(state["language"], "clarify_no_symptom"))
        state["empty_replies"] = 0

        # red flags interrupt immediately (rules only here: fast and deterministic) -- even instead of a re-ask
        prov = R.assess(build_case(state))
        if prov.emergency:
            state["status"] = "emergency"
            state["assessment"] = prov.to_dict()
            question, stopped = None, "emergency"
            if prov.followup_recommended and state["turns"] < self.max_turns:
                if reask and state["pending"]:
                    question, stopped = self._render_question(state), None
                elif self._pick(state, prov.level) is not None:
                    question, stopped = self._render_question(state), None
            if question is None:
                state["pending"] = None
            return self._turn(state, "emergency", det, changed, notes, assessment=prov, question=question, stopped_because=stopped)
        if state["status"] == "emergency":
            state["status"] = "collecting"                                  # the patient corrected the red-flag symptom
        if reask and state["pending"]:
            return self._turn(state, "question", det, changed, notes, question=self._render_question(state))

        if state["status"] == "assessed":                                   # new info after the result: just update it
            return self._finish(state, notes, det, changed, "update")
        if state["turns"] >= self.max_turns:
            return self._finish(state, notes, det, changed, "max_turns")
        nxt = self._pick(state, prov.level)
        if nxt is None:
            return self._finish(state, notes, det, changed, "no_more_questions")
        return self._turn(state, "question", det, changed, notes, question=self._render_question(state))

    def _set_pending_core_symptoms(self, state: dict[str, Any]) -> None:
        p = state["pending"]
        if not (p and p["id"] == "core.symptoms"):
            self._set_pending(state, bank_by_id()["core.symptoms"])

    def _pick(self, state: dict[str, Any], provisional: str) -> Question | None:
        """Choose and register the next question (bank first, then an LLM extra); ``None`` = nothing left."""
        cands = self.candidates(state, provisional)
        if cands:
            self._set_pending(state, cands[0])
            return cands[0]
        extra = self._llm_question(state)
        if extra:
            q = Question(f"llm.{len(state['llm_questions']) + 1}", extra["slot"], "text", 900)
            state["llm_questions"].append({"slot": extra["slot"], "text": extra["text"]})
            self._set_pending(state, q, text=extra["text"], llm=True)
            return q
        return None

    # -- public: recompute after documents changed ---------------------------------------------
    def reassess(self, state: dict[str, Any]) -> Turn:
        """Re-run the assessment (e.g. after the patient confirmed or removed document findings)."""
        if not present_symptoms(state) and not any(f.get("confirmed") for f in state["findings"]):
            return self._turn(state, "clarify", None, False, [], message=i18n.template(state["language"], "clarify_no_symptom"))
        return self._finish(state, [], None, False, "update")
