"""Risk assessment v2: transparent, deterministic, data-driven (``data/risk_rules.json``).

The rule engine is the backbone.  An optional LLM "second opinion" can only *raise* the level
(final = max(rules, LLM)); disagreements are counted in the log.  Red flags always win.  When the
picture is incomplete and the score is close to the next level we escalate rather than downplay.

The output is a *preliminary risk level*, never a diagnosis: reasons only say which findings
raised the level, and the UI/exports always carry the disclaimer.
"""
from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any

from config import DATA_DIR
from modules import i18n
from modules import language as L
from modules.extraction import IMPLIES, Duration, SEVERITY_ORDER, format_duration

log = logging.getLogger(__name__)

LEVELS = ["Low", "Medium", "High"]
INSUFFICIENT = "Insufficient Information"


@lru_cache(maxsize=1)
def load_rules() -> dict[str, Any]:
    return json.loads((DATA_DIR / "risk_rules.json").read_text("utf-8"))


def level_rank(level: str) -> int:
    return LEVELS.index(level) if level in LEVELS else -1


def max_level(a: str, b: str) -> str:
    return a if level_rank(a) >= level_rank(b) else b


def age_group(age: float | None, rules: dict[str, Any] | None = None) -> str | None:
    """infant (<1y) | child (<18) | adult (<65) | elderly, or ``None`` when age is unknown."""
    if age is None:
        return None
    for g in (rules or load_rules())["age"]["groups"]:
        if age < g["max"]:
            return g["id"]
    return "elderly"


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _medication_phrases() -> "L.PhraseSet":
    pairs: list[tuple[str, str]] = []
    for cls, spec in load_rules()["medication_classes"].items():
        if cls.startswith("_"):
            continue
        pairs += [(cls, n) for n in spec["names"]]
    for code in i18n.supported_codes():
        for cls, phrases in i18n.get_language(code).data["lexicon"].get("medication_classes", {}).items():
            pairs += [(cls, ph) for ph in phrases]
    return L.PhraseSet.from_pairs(pairs, prefix=True)


def medication_classes(texts: list[str]) -> list[str]:
    """Medicine classes (anticoagulant, ...) mentioned in ``texts`` -- names only, nothing is inferred."""
    found: list[str] = []
    for text in texts:
        for m in L.find_matches(L.tokenize(L.normalize_text(text)), _medication_phrases(), resolve=False):
            if m.key not in found:
                found.append(m.key)
    return found


@dataclass
class Case:
    """Everything the engine looks at (built from the session; no free text)."""

    symptoms: dict[str, bool] = field(default_factory=dict)         # canonical -> present?
    severity: str | None = None
    duration_hours: float | None = None
    duration: dict[str, Any] | None = None                          # {hours,n,unit,rel} as the patient said it
    onset: str | None = None
    age_years: float | None = None
    sex: str | None = None
    pregnant: bool | None = None
    conditions: list[str] = field(default_factory=list)
    conditions_known: bool = False
    context: dict[str, Any] = field(default_factory=dict)           # answers to follow-up questions (slot -> value)
    medications: list[str] = field(default_factory=list)            # free text or names; classified by medication_classes()
    temperature_c: float | None = None
    findings: list[dict[str, Any]] = field(default_factory=list)    # only user-confirmed document findings

    def present(self) -> list[str]:
        return [s for s, v in self.symptoms.items() if v]

    def confirmed_findings(self) -> list[dict[str, Any]]:
        return [f for f in self.findings if f.get("confirmed")]


@dataclass
class Reason:
    """One explainable contribution, rendered per language by :func:`render_reason`."""

    code: str
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "params": self.params}


@dataclass
class RedFlag:
    id: str
    tier: str                      # emergency | urgent
    symptoms: list[str]
    category: str = "medical"      # medical | mental
    followup: bool = False
    lab: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "tier": self.tier, "symptoms": self.symptoms, "category": self.category,
                "followup": self.followup, "lab": self.lab}


@dataclass
class Assessment:
    level: str
    score: float
    reasons: list[Reason] = field(default_factory=list)
    red_flags: list[RedFlag] = field(default_factory=list)
    confidence: float = 0.0
    confidence_label: str = "low"
    would_change: list[str] = field(default_factory=list)
    rule_level: str = INSUFFICIENT
    llm_level: str | None = None
    disagreement: bool = False
    age_group: str | None = None
    doctor: str = "general"

    @property
    def emergency(self) -> bool:
        return any(f.tier == "emergency" for f in self.red_flags)

    @property
    def emergency_kind(self) -> str | None:
        flags = [f for f in self.red_flags if f.tier == "emergency"]
        if not flags:
            return None
        return "mental" if any(f.category == "mental" for f in flags) else "medical"

    @property
    def followup_recommended(self) -> bool:
        return self.emergency and all(f.followup for f in self.red_flags if f.tier == "emergency")

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level, "score": self.score, "reasons": [r.to_dict() for r in self.reasons],
            "red_flags": [f.to_dict() for f in self.red_flags], "confidence": round(self.confidence, 2),
            "confidence_label": self.confidence_label, "would_change": list(self.would_change),
            "rule_level": self.rule_level, "llm_level": self.llm_level, "disagreement": self.disagreement,
            "age_group": self.age_group, "doctor": self.doctor, "emergency": self.emergency,
            "emergency_kind": self.emergency_kind, "followup_recommended": self.followup_recommended,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Assessment":
        return cls(
            level=d["level"], score=d["score"], reasons=[Reason(r["code"], r.get("params", {})) for r in d.get("reasons", [])],
            red_flags=[RedFlag(f["id"], f["tier"], f["symptoms"], f.get("category", "medical"), f.get("followup", False), f.get("lab"))
                       for f in d.get("red_flags", [])],
            confidence=d.get("confidence", 0.0), confidence_label=d.get("confidence_label", "low"),
            would_change=d.get("would_change", []), rule_level=d.get("rule_level", d["level"]), llm_level=d.get("llm_level"),
            disagreement=d.get("disagreement", False), age_group=d.get("age_group"), doctor=d.get("doctor", "general"),
        )


# ---------------------------------------------------------------------------
# Core evaluation
# ---------------------------------------------------------------------------
@dataclass
class _Core:
    score: float = 0.0
    reasons: list[Reason] = field(default_factory=list)
    flags: list[RedFlag] = field(default_factory=list)
    floor: str = "Low"


def _flag_matches(rule: dict[str, Any], case: Case, present: set[str]) -> list[str]:
    """Symptoms that trigger ``rule`` for ``case`` (empty list = no match)."""
    if rule.get("age_max") is not None and (case.age_years is None or case.age_years > rule["age_max"]):
        return []
    if rule.get("pregnant") and case.pregnant is not True:
        return []
    if rule.get("all_severity") and case.severity not in rule["all_severity"]:
        return []
    if rule.get("all"):
        return list(rule["all"]) if set(rule["all"]) <= present else []
    return [s for s in rule.get("any", []) if s in present]


def _finding_key(f: dict[str, Any]) -> str:
    return str(f.get("id") or f.get("name") or "").lower()


def _evaluate(case: Case, rules: dict[str, Any]) -> _Core:
    core = _Core()
    present = set(case.present())
    findings = [f for f in case.confirmed_findings() if f.get("kind") in ("lab", "vital")]

    # 1. red flags (symptom rules, then lab emergencies)
    for rule in rules["red_flags"]:
        hit = _flag_matches(rule, case, present)
        if hit:
            core.flags.append(RedFlag(rule["id"], rule["tier"], hit, rule.get("category", "medical"), bool(rule.get("followup"))))
    labs = rules["labs"]
    for f in findings:
        for em in labs["emergency"]:
            if _finding_key(f) == em["lab"] and f.get("flag") in em["flags"]:
                core.flags.append(RedFlag(f"lab_{em['lab']}", "emergency", [], "medical", False, lab=f.get("name") or em["lab"]))
    if core.flags:
        names = [s for fl in core.flags for s in fl.symptoms] or [fl.lab for fl in core.flags if fl.lab]
        core.reasons.append(Reason("red_flag", {"items": list(dict.fromkeys(names))}))
    if any(f.tier == "urgent" for f in core.flags):
        core.floor = "Medium"

    # 2. weighted symptoms x severity
    # a more specific symptom replaces the general one it implies ("high fever" counts once, not with "fever")
    scored = present - {base for sup, base in IMPLIES.items() if sup in present}
    base = 0.0
    for s in scored:
        base += rules["symptom_weights"].get(s, rules["unknown_symptom_weight"])
    sev = case.severity if case.severity in SEVERITY_ORDER else "unknown"
    mult = rules["severity_multiplier"][sev]
    score = base * mult
    if present:
        core.reasons.append(Reason("symptoms", {"items": sorted(scored)}))
    if case.severity in SEVERITY_ORDER:
        core.reasons.append(Reason("severity", {"value": case.severity}))

    # 3. duration and onset
    if case.duration_hours is not None and present:
        pts = [d["points"] for d in rules["duration_points"] if case.duration_hours >= d["min_hours"]]
        if pts:
            score += max(pts)
            core.reasons.append(Reason("duration", dict(case.duration or {"hours": case.duration_hours})))
    if case.onset and present:
        pts = rules["onset_points"].get(case.onset, 0)
        if pts:
            score += pts
            core.reasons.append(Reason("onset_sudden"))

    # 4. age, pregnancy, chronic conditions
    group = age_group(case.age_years, rules)
    if group and present:
        pts = rules["age"]["points"].get(group, 0)
        if group == "child" and case.age_years is not None and case.age_years < 5:
            pts += rules["age"]["child_under_5_extra"]
        if pts:
            score += pts
            core.reasons.append(Reason("age_group", {"value": group}))
    if case.pregnant is True and present:
        score += rules["pregnancy_points"]
        core.reasons.append(Reason("pregnancy"))
    if present:
        cpts = [(c, rules["condition_points"].get(c, 0.5)) for c in case.conditions]
        total = min(rules["condition_cap"], sum(p for _, p in cpts))
        if total:
            score += total
            core.reasons.append(Reason("condition", {"items": [c for c, _ in cpts]}))

    # 4b. medicines that change how a symptom should be read
    meds = list(case.medications) + [str(f.get("name") or "") for f in case.confirmed_findings() if f.get("kind") == "medication"]
    if meds and present:
        used = []
        for cls in medication_classes(meds):
            spec = rules["medication_classes"].get(cls)
            if spec and present & set(spec["with_any"]):
                score += spec["points"]
                core.floor = max_level(core.floor, spec.get("floor", "Low"))
                used.append(cls)
        if used:
            core.reasons.append(Reason("medication", {"items": used}))

    # 4c. answers to follow-up questions that matter for the symptoms reported
    ctx_used = []
    for m in rules["slot_modifiers"]:
        if "slot" in m and case.context.get(m["slot"]) == m["value"] and present & set(m["requires_any"]):
            score += m["points"]
            core.floor = max_level(core.floor, m.get("floor", "Low"))
            ctx_used.append(m["key"])
    if ctx_used:
        core.reasons.append(Reason("context", {"items": ctx_used}))

    # 5. temperature
    if case.temperature_c is not None:
        hit = [t for t in rules["temperature_points"] if case.temperature_c >= t["min_c"]]
        if hit:
            best = max(hit, key=lambda t: t["points"])
            score += best["points"]
            if best.get("floor"):
                core.floor = max_level(core.floor, best["floor"])

    # 6. symptom combinations
    for combo in rules["combos"]:
        if not set(combo["all"]) <= present:
            continue
        if combo.get("onset") and case.onset != combo["onset"]:
            continue
        if combo.get("min_hours") and (case.duration_hours is None or case.duration_hours < combo["min_hours"]):
            continue
        score += combo["points"]
        if len(combo["all"]) > 1:
            core.reasons.append(Reason("combo", {"items": list(combo["all"])}))
        if combo.get("floor"):
            core.floor = max_level(core.floor, combo["floor"])

    # 7. document findings (only ones the patient confirmed)
    abnormal = [f for f in findings if f.get("flag") not in (None, "normal", "unknown")]
    crit = [f for f in abnormal if str(f.get("flag", "")).startswith("critical")]
    plain = [f for f in abnormal if f not in crit]
    lab_pts = min(labs["abnormal_cap"], len(plain) * labs["abnormal_points"]) + min(labs["critical_cap"], len(crit) * labs["critical_points"])
    if abnormal:
        score += lab_pts
        core.reasons.append(Reason("lab_abnormal", {"items": [{"name": f.get("name") or f.get("id"), "flag": f.get("flag")} for f in abnormal]}))
        if crit:
            core.floor = max_level(core.floor, labs["critical_floor"])
    for lc in labs["combos"]:
        for f in abnormal:
            if _finding_key(f) == lc["lab"] and f.get("flag") in lc["flags"] and present & set(lc["any_symptom"]):
                score += lc["points"]
                if lc.get("floor"):
                    core.floor = max_level(core.floor, lc["floor"])
    core.score = round(score, 1)
    return core


def _level_for(core: _Core, rules: dict[str, Any]) -> str:
    if any(f.tier == "emergency" for f in core.flags):
        return "High"
    t = rules["thresholds"]
    level = "High" if core.score >= t["high"] else "Medium" if core.score >= t["medium"] else "Low"
    return max_level(level, core.floor)


def _completeness(case: Case, rules: dict[str, Any]) -> float:
    known = {
        "symptoms": bool(case.present()), "duration": case.duration_hours is not None, "severity": case.severity is not None,
        "age": case.age_years is not None, "conditions": case.conditions_known or bool(case.conditions),
    }
    fields_ = rules["confidence"]["fields"]
    return sum(1 for f in fields_ if known.get(f)) / len(fields_)


def _needs_pregnancy_question(case: Case) -> bool:
    return case.pregnant is None and case.sex in (None, "female") and (case.age_years is None or 12 <= case.age_years <= 55)


def _would_change(case: Case, current: str, rules: dict[str, Any]) -> list[str]:
    """Missing fields whose plausible worst-case value would raise the level."""
    cf = rules["counterfactuals"]
    trials: list[tuple[str, Case]] = []
    if case.age_years is None:
        trials.append(("age", replace(case, age_years=cf["age"]["worst"])))
    if case.duration_hours is None:
        trials.append(("duration", replace(case, duration_hours=cf["duration"]["worst"])))
    if case.severity is None:
        trials.append(("severity", replace(case, severity=cf["severity"]["worst"])))
    if not (case.conditions_known or case.conditions):
        trials.append(("conditions", replace(case, conditions=list(cf["conditions"]["worst"]))))
    if _needs_pregnancy_question(case):
        trials.append(("pregnancy", replace(case, pregnant=cf["pregnancy"]["worst"])))
    out = []
    for name, trial in trials:
        if level_rank(_level_for(_evaluate(trial, rules), rules)) > level_rank(current):
            out.append(name)
    return out


def _doctor(case: Case, flags: list[RedFlag], rules: dict[str, Any]) -> str:
    d = rules["doctor"]
    if any(f.tier == "emergency" for f in flags):
        return "emergency"
    if case.age_years is not None and case.age_years < d["pediatrician_max_age"]:
        return "pediatrician"
    if case.pregnant and d["obstetrician_if_pregnant"]:
        return "obstetrician"
    return "general"


def summary_for_llm(case: Case) -> dict[str, Any]:
    """De-identified structured summary (no names, no free text) for the optional second opinion."""
    return {
        "present_symptoms": case.present(), "denied_symptoms": [s for s, v in case.symptoms.items() if not v],
        "severity": case.severity, "duration_hours": case.duration_hours, "onset": case.onset,
        "age_group": age_group(case.age_years), "sex": case.sex, "pregnant": case.pregnant,
        "chronic_conditions": case.conditions, "medication_classes": medication_classes(case.medications), "temperature_c": case.temperature_c,
        "abnormal_findings": [{"name": f.get("name"), "flag": f.get("flag")} for f in case.confirmed_findings()
                              if f.get("flag") not in (None, "normal", "unknown")],
    }


def assess(case: Case, llm: Any = None, rules: dict[str, Any] | None = None) -> Assessment:
    """Full assessment: rules -> uncertainty escalation -> optional LLM second opinion (max wins)."""
    rules = rules or load_rules()
    group = age_group(case.age_years, rules)
    if not case.present() and not case.confirmed_findings():
        return Assessment(INSUFFICIENT, 0.0, rule_level=INSUFFICIENT, confidence=0.0, age_group=group)

    core = _evaluate(case, rules)
    level = _level_for(core, rules)
    completeness = _completeness(case, rules)
    conf_cfg = rules["confidence"]
    label = "high" if completeness >= conf_cfg["high"] else "medium" if completeness >= conf_cfg["medium"] else "low"
    if any(f.tier == "emergency" for f in core.flags):
        label, completeness = "high", max(completeness, 0.9)

    # when information is thin and we are close to the next level, escalate rather than downplay
    t = rules["thresholds"]
    if label == "low" and level != "High" and not any(f.tier == "emergency" for f in core.flags):
        nxt = t["medium"] if level == "Low" else t["high"]
        if core.score >= nxt - conf_cfg["uncertain_escalation_margin"]:
            level = "Medium" if level == "Low" else "High"
            core.reasons.append(Reason("uncertainty"))

    out = Assessment(level=level, score=core.score, reasons=core.reasons, red_flags=core.flags, confidence=completeness,
                     confidence_label=label, rule_level=level, age_group=group)
    out.would_change = _would_change(case, level, rules) if level != "High" else []

    if llm is not None and level != "High" and getattr(llm, "available", False):
        opinion = llm.second_opinion(summary_for_llm(case), sorted(rules["symptom_weights"]))
        if opinion and opinion.get("level") in LEVELS:
            out.llm_level = opinion["level"]
            if out.llm_level != level:
                out.disagreement = True
                log.info("risk disagreement rule=%s llm=%s", level, out.llm_level)
            if level_rank(out.llm_level) > level_rank(level):
                out.level = out.llm_level
                out.reasons.append(Reason("llm_escalation"))
    out.doctor = _doctor(case, out.red_flags, rules)
    return out


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def condition_display(lang: str, key: str) -> str:
    """Patient-language word for a canonical chronic condition (first entry of the lexicon list)."""
    for code in (i18n.normalize_language(lang), "en"):
        words = i18n.get_language(code).data["lexicon"]["conditions"].get(key)
        if words:
            return words[0]
    return key


def _flag_word(lang: str, flag: str | None) -> str:
    if flag and "low" in flag:
        return i18n.ui(lang, "finding_low")
    if flag and "high" in flag:
        return i18n.ui(lang, "finding_high")
    return i18n.ui(lang, "finding_normal")


def render_reason(r: Reason, lang: str) -> str:
    """Localised sentence for one reason (static templates only; never LLM text)."""
    p = r.params
    if r.code in ("red_flag", "symptoms", "combo"):
        items = [i18n.symptom_display(lang, s) for s in p.get("items", [])]
        return i18n.reason(lang, r.code, items=i18n.join_list(lang, items))
    if r.code == "condition":
        return i18n.reason(lang, "condition", items=i18n.join_list(lang, [condition_display(lang, c) for c in p.get("items", [])]))
    if r.code == "medication":
        return i18n.reason(lang, "medication", items=i18n.join_list(lang, [i18n.template(lang, "med_class", c) for c in p.get("items", [])]))
    if r.code == "context":
        return i18n.reason(lang, "context", items=i18n.join_list(lang, [i18n.template(lang, "context", c) for c in p.get("items", [])]))
    if r.code == "severity":
        return i18n.reason(lang, "severity", value=i18n.template(lang, "severity", p.get("value", "unknown")))
    if r.code == "duration":
        return i18n.reason(lang, "duration", value=format_duration(Duration.from_dict(p), lang))
    if r.code == "age_group":
        return i18n.reason(lang, "age_group", value=i18n.template(lang, "age_group", p.get("value", "adult")))
    if r.code == "lab_abnormal":
        items = [f"{x.get('name')} ({_flag_word(lang, x.get('flag'))})" for x in p.get("items", [])]
        return i18n.reason(lang, "lab_abnormal", items=i18n.join_list(lang, items))
    return i18n.reason(lang, r.code)


def render_reasons(a: Assessment, lang: str) -> list[str]:
    return [render_reason(r, lang) for r in a.reasons]


def case_copy(case: Case, **changes: Any) -> Case:
    """Helper for tests/what-if analysis."""
    return replace(copy.deepcopy(case), **changes)
