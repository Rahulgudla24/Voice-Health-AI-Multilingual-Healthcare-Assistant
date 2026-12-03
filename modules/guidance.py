"""Patient-facing result: level text, next steps, home care, warning signs, emergency block, sources.

Everything that is safety-critical comes from *static, vetted templates* in
``data/languages/<code>.json`` (disclaimer, level text, next-step checklist, emergency wording).  The
curated knowledge base (``data/knowledge/guidance.json``) only selects which vetted statements apply and
which real pages back them.  The optional LLM may add a short "in simple words" paragraph, but only for
non-emergency results, only when it passes the script self-check and a no-diagnosis/no-dosage scan.
"""
from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from typing import Any
from urllib.parse import quote

from config import DATA_DIR
from modules import i18n
from modules import risk as R
from modules.extraction import Duration, format_duration

log = logging.getLogger(__name__)

MAX_HOME_CARE, MAX_WARNINGS, MAX_SEE = 6, 5, 3
_DOSE = re.compile(r"\d+(?:[.,]\d+)?\s*(?:mg|mcg|µg|ml|mL|g|iu|IU|units?|tablets?|tabs?|pills?|capsules?|drops?|tsp|tbsp)\b", re.I)
_DIAGNOSIS = re.compile(r"(?:you (?:have|are suffering from|may have|probably have)\s+(?:a |an |the )?(?:[a-z]+\s){0,2}(?:infection|disease|syndrome|cancer|"
                        r"flu|influenza|malaria|dengue|typhoid|covid|pneumonia|tuberculosis|diabetes|asthma|attack|stroke)|diagnos(?:ed|is of)|prescrib|"
                        r"take (?:one|two|\d+) )", re.I)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def load_knowledge() -> dict[str, Any]:
    return json.loads((DATA_DIR / "knowledge" / "guidance.json").read_text("utf-8"))


@lru_cache(maxsize=1)
def load_countries() -> dict[str, Any]:
    return json.loads((DATA_DIR / "countries.json").read_text("utf-8"))


def country(code: str | None) -> dict[str, Any]:
    """Emergency numbers for ``code`` (falls back to the generic entry)."""
    data = load_countries()
    key = (code or data["default"]).upper()
    entry = data["countries"].get(key) or data["countries"]["OTHER"]
    return {**entry, "code": key if key in data["countries"] else "OTHER"}


def countries_public() -> list[dict[str, str]]:
    return [{"code": k, "name": v["name"]} for k, v in load_countries()["countries"].items()]


def hospital_url(lat: float | None = None, lng: float | None = None) -> str:
    """Map search for the nearest hospital (uses the device location when no coordinates are given)."""
    if lat is not None and lng is not None and -90 <= lat <= 90 and -180 <= lng <= 180:
        return f"https://www.google.com/maps/search/{quote('hospital emergency')}/@{lat:.5f},{lng:.5f},14z"
    return "https://www.google.com/maps/search/?api=1&query=" + quote("nearest hospital emergency")


def _tel(number: str) -> str:
    return "tel:" + re.sub(r"[^\d+]", "", number)


# ---------------------------------------------------------------------------
# Safety scan for generated prose
# ---------------------------------------------------------------------------
def violates_safety(text: str) -> bool:
    """True if generated text looks like a diagnosis, a prescription or a dosage instruction."""
    return bool(_DOSE.search(text) or _DIAGNOSIS.search(text))


# ---------------------------------------------------------------------------
# Emergency block
# ---------------------------------------------------------------------------
def emergency_block(lang: str, country_code: str | None, kind: str = "medical", lat: float | None = None,
                    lng: float | None = None) -> dict[str, Any]:
    """Localised, high-contrast emergency content: text, tap-to-call links, nearest-hospital link, spoken text."""
    c = country(country_code)
    number = c["emergency"]
    title = i18n.template(lang, "emergency_title")
    helpline = c.get("mental_helpline")
    if kind == "mental" and helpline:
        body = i18n.template(lang, "emergency_body_mental", number=number, helpline=helpline)
    else:
        body = i18n.template(lang, "emergency_body", number=number)
    block: dict[str, Any] = {
        "kind": kind, "country": c["code"], "title": title, "body": body, "number": number,
        "call": {"label": i18n.template(lang, "call_button", number=number), "tel": _tel(number), "number": number},
        "ambulance": None, "helpline": None,
        "hospital": {"label": i18n.template(lang, "hospital_link"), "url": hospital_url(lat, lng)},
        "speak": f"{title}. {body}",
    }
    amb = c.get("ambulance")
    if amb and amb != number:
        block["ambulance"] = {"label": i18n.template(lang, "call_ambulance", number=amb), "tel": _tel(amb), "number": amb}
    if helpline and kind == "mental":                      # a mental-health line is noise (and misleading) in a cardiac emergency
        block["helpline"] = {"label": i18n.template(lang, "call_helpline", number=helpline), "tel": _tel(helpline), "number": helpline}
    return block


# ---------------------------------------------------------------------------
# Knowledge selection
# ---------------------------------------------------------------------------
def _topic_applies(topic: dict[str, Any], present: set[str], slots: dict[str, Any]) -> bool:
    w = topic.get("when") or {}
    if "any_symptom" in w and not present & set(w["any_symptom"]):
        return False
    return all(slots.get(k) == v for k, v in (w.get("slot_eq") or {}).items())


def select_knowledge(present: set[str], slots: dict[str, Any]) -> dict[str, Any]:
    """Ordered, de-duplicated statement keys per section + the topics used."""
    kb = load_knowledge()
    topics = [(name, t) for name, t in kb["topics"].items() if not t.get("fallback") and _topic_applies(t, present, slots)]
    if not topics:
        topics = [(name, t) for name, t in kb["topics"].items() if t.get("fallback")]
    out: dict[str, list[str]] = {"home_care": [], "warning": [], "see_doctor": []}
    for _, t in topics:
        for section in out:
            for key in t.get(section, []):
                if key not in out[section]:
                    out[section].append(key)
    out["warning"], out["see_doctor"] = out["warning"][:MAX_WARNINGS], out["see_doctor"][:MAX_SEE]
    # a generic 'no self-medication' reminder always closes the home-care list
    if out["home_care"]:
        out["home_care"] = [k for k in out["home_care"] if k != "no_self_medicate"][:MAX_HOME_CARE - 1] + ["no_self_medicate"]
    out["topics"] = [name for name, _ in topics]                                   # type: ignore[assignment]
    return out


def sources_for(keys: set[str], topics: list[str]) -> list[dict[str, str]]:
    """Real pages that back at least one statement actually shown."""
    kb = load_knowledge()
    seen: dict[str, dict[str, str]] = {}
    for name in topics:
        for sid in kb["topics"][name].get("sources", []):
            s = kb["sources"][sid]
            if set(s["supports"]) & keys and sid not in seen:
                seen[sid] = {"id": sid, "title": s["title"], "publisher": s["publisher"], "url": s["url"], "retrieved": s["retrieved"]}
    return list(seen.values())


# ---------------------------------------------------------------------------
# Facts (what the patient told us) for the result card and the doctor summary
# ---------------------------------------------------------------------------
def _age_text(lang: str, age: float) -> str:
    if age < 1:
        return i18n.template(lang, "duration_fmt", "month", n=max(1, round(age * 12)))
    return i18n.template(lang, "duration_fmt", "year", n=f"{age:g}")


def fact_rows(state: dict[str, Any], lang: str) -> list[dict[str, str]]:
    """Labelled rows of what was understood (only things that are known)."""
    f = state["facts"]
    label = lambda key: i18n.template(lang, "fact_labels", key)          # noqa: E731
    rows: list[dict[str, str]] = []
    if f["duration"]:
        rows.append({"key": "duration", "label": label("duration"), "value": format_duration(Duration.from_dict(f["duration"]), lang)})
    if f["severity"]:
        rows.append({"key": "severity", "label": label("severity"), "value": i18n.template(lang, "severity", f["severity"])})
    if f["temperature_c"] is not None:
        rows.append({"key": "temperature", "label": label("temperature"), "value": f"{f['temperature_c']:.1f} °C"})
    if f["age"] is not None:
        rows.append({"key": "age", "label": label("age"), "value": _age_text(lang, f["age"])})
    if f["sex"]:
        rows.append({"key": "sex", "label": label("sex"), "value": i18n.ui(lang, f["sex"])})
    if f["pregnant"] is not None:
        rows.append({"key": "pregnant", "label": label("pregnant"), "value": i18n.ui(lang, "yes" if f["pregnant"] else "no")})
    if f["conditions"]:
        rows.append({"key": "conditions", "label": label("conditions"),
                     "value": i18n.join_list(lang, [R.condition_display(lang, c) for c in f["conditions"]])})
    if f["medications"]:
        rows.append({"key": "medications", "label": label("medications"), "value": ", ".join(f["medications"])})
    if f["allergies"]:
        rows.append({"key": "allergies", "label": label("allergies"), "value": ", ".join(f["allergies"])})
    return rows


def finding_rows(state: dict[str, Any], lang: str) -> list[dict[str, str]]:
    """Confirmed document findings that were used (abnormal ones first)."""
    rows = []
    for fd in state["findings"]:
        if not fd.get("confirmed") or fd.get("removed") or fd.get("kind") not in ("lab", "vital"):
            continue
        flag = fd.get("flag") or "unknown"
        value = " ".join(str(x) for x in (fd.get("value"), fd.get("unit")) if x not in (None, ""))
        rows.append({"name": fd.get("name") or fd.get("id") or "", "value": value, "flag": flag,
                     "flag_label": R._flag_word(lang, flag) if flag not in ("unknown",) else ""})
    rows.sort(key=lambda r: (r["flag"] == "normal", r["name"]))
    return rows


# ---------------------------------------------------------------------------
# Result card
# ---------------------------------------------------------------------------
def build_result(state: dict[str, Any], assessment: R.Assessment, lang: str | None = None, country_code: str | None = None, *,
                 llm: Any = None, lat: float | None = None, lng: float | None = None) -> dict[str, Any]:
    """Complete, localised result payload for the UI, the printable summary and text-to-speech."""
    lang = i18n.normalize_language(lang or state["language"])
    level = assessment.level
    c = country(country_code)
    present = {s for s, v in state["facts"]["symptoms"].items() if v}
    emergency = assessment.emergency
    number = c["emergency"]

    reasons = R.render_reasons(assessment, lang)
    flags = [{"id": f.id, "tier": f.tier, "label": i18n.join_list(lang, [i18n.symptom_display(lang, s) for s in f.symptoms] or ([f.lab] if f.lab else []))}
             for f in assessment.red_flags]
    doctor = i18n.template(lang, "doctor", assessment.doctor)

    steps = i18n.template_list(lang, "steps", level, number=number, doctor=doctor)
    kb = select_knowledge(present, state["facts"]["slots"]) if level in R.LEVELS else {"home_care": [], "warning": [], "see_doctor": [], "topics": []}
    show_care = level in ("Low", "Medium")
    home = [i18n.kb_text(lang, k) for k in kb["home_care"]] if show_care else []
    watch = [i18n.kb_text(lang, k) for k in kb["warning"]] if show_care else []
    see = [i18n.kb_text(lang, k) for k in kb["see_doctor"]] if show_care else []
    used_keys = set(kb["home_care"] + kb["warning"] + kb["see_doctor"]) if show_care else set()
    sources = sources_for(used_keys, kb["topics"])

    block = emergency_block(lang, c["code"], assessment.emergency_kind or "medical", lat, lng) if emergency else None
    if emergency:
        sources += [{k: v for k, v in s.items() if k != "for"} for s in c.get("sources", [])
                    if s.get("for") in (None, "emergency") or (assessment.emergency_kind == "mental" and s.get("for") == "mental")]

    findings = finding_rows(state, lang)
    notes: list[str] = []
    if llm is not None and getattr(llm, "enabled", False) and not getattr(llm, "available", True):
        notes.append(i18n.template(lang, "assistant_offline_note"))
    explanation = None if emergency else _explain(llm, lang, assessment, reasons)
    if assessment.confidence_label == "low" and level in R.LEVELS:
        notes.append(i18n.template(lang, "confidence", "low"))
    would = [i18n.template(lang, "missing", k) for k in assessment.would_change if i18n.template(lang, "missing", k) != f"missing.{k}"]

    headline = i18n.template(lang, "next", level, number=number)
    level_label = i18n.template(lang, "level", level)
    symptoms_txt = i18n.join_list(lang, [i18n.symptom_display(lang, s) for s in sorted(present)])
    summary = i18n.template(lang, "summary_intro", symptoms=symptoms_txt) if present else i18n.template(lang, "summary_none")
    disclaimer = i18n.template(lang, "disclaimer")
    speak = " ".join(x for x in [block["speak"] if block else "", level_label + ".", headline, i18n.template(lang, "disclaimer_short")] if x)
    return {
        "lang": lang, "level": level, "level_label": level_label, "score": assessment.score, "headline": headline,
        "emergency": block, "summary": summary, "facts": fact_rows(state, lang), "why": reasons, "red_flags": flags,
        "red_flags_title": i18n.ui(lang, "red_flags_title"),
        "next_steps": steps, "doctor": doctor if level == "Medium" else "", "home_care": home, "home_care_title": i18n.template(lang, "home_care_title"), "warning_signs": watch, "see_doctor": see,
        "confidence": assessment.confidence, "confidence_label": i18n.template(lang, "confidence", assessment.confidence_label),
        "would_change_intro": i18n.template(lang, "would_change_intro") if would else "", "would_change": would,
        "findings": findings, "document_used": i18n.template(lang, "document_used") if any(f["flag"] != "unknown" for f in findings) else "",
        "explanation": explanation, "sources": sources, "notes": notes, "disclaimer": disclaimer,
        "disclaimer_short": i18n.template(lang, "disclaimer_short"), "no_diagnosis": i18n.template(lang, "no_diagnosis"), "speak": speak,
        "llm_level": assessment.llm_level, "rule_level": assessment.rule_level,
    }


def _explain(llm: Any, lang: str, a: R.Assessment, reasons: list[str]) -> dict[str, str] | None:
    """Optional 'in simple words' paragraph (LLM); ``None`` when unavailable or when it fails any safety check."""
    if llm is None or not getattr(llm, "available", False) or a.level not in R.LEVELS:
        return None
    task = ("Explain this PRELIMINARY triage result to the patient in 2 or 3 short, simple sentences. Do not name or suggest any disease, "
            "do not mention medicines or doses, do not promise anything, and say clearly that only a doctor can diagnose.")
    content = json.dumps({"preliminary_level": a.level, "reasons": [R.render_reasons(a, "en")]}, ensure_ascii=False)
    try:
        text = llm.localized_text(task, content, lang)
    except Exception:                                  # noqa: BLE001 - never let optional prose break the result
        return None
    if not text or len(text) > 600 or violates_safety(text):
        if text:
            log.info("generated explanation rejected by the safety scan")
        return None
    return {"title": i18n.template(lang, "explanation_title"), "text": text}


def spoken_question(question: dict[str, Any]) -> str:
    return question["text"]
