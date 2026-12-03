"""Turn free text (typed or transcribed) into structured clinical facts.

Everything here is deterministic and data-driven (``data/languages/<code>.json``), so it works
offline.  An LLM may *add* facts through :func:`merge_extractions`; it can never remove a symptom
the rules found (when uncertain we keep the more cautious reading).

Handles: multi-symptom utterances, negation ("no fever", "காய்ச்சல் இல்லை"), corrections (the latest
explicit statement wins), durations, severity, onset, age, sex, pregnancy, chronic conditions,
temperature, third-person reports ("my mother has ...") and answers to the dialogue's questions.

Privacy: nothing in this module logs user text.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from modules import i18n
from modules import language as L

# canonical symptom -> base symptom it also implies (so rules that key on the base still fire)
IMPLIES: dict[str, str] = {
    "high fever": "fever",
    "sudden severe headache": "headache",
    "vomiting blood": "vomiting",
    "coughing blood": "cough",
}
SEVERITY_ORDER = {"mild": 1, "moderate": 2, "severe": 3}
_HOURS = {"hour": 1.0, "day": 24.0, "week": 168.0, "month": 720.0, "year": 8760.0}
_REL_HOURS = {"today": 3.0, "this_morning": 8.0, "last_night": 12.0, "yesterday": 24.0, "few_days": 72.0, "long": 720.0}
_AGE_RANGE = (0.0, 120.0)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def ascii_digits(text: str) -> str:
    """Map any Unicode decimal digit (Tamil, Devanagari, Malayalam, ...) to ``0-9``."""
    return "".join(str(unicodedata.digit(c)) if c.isdigit() and unicodedata.category(c) == "Nd" else c for c in text)


def _prep(text: str | None, code: str) -> tuple[str, list[L.Tok]]:
    """Normalise ``text`` and tokenise it, splitting ``38c`` / ``2days`` into number + word."""
    norm = L.normalize_text(ascii_digits(text or ""))
    base = L.tokenize(norm, L.break_words(code))
    toks: list[L.Tok] = []
    for t in base:
        m = re.fullmatch(r"(\d+(?:\.\d+)?)([^\W\d_].*)", t.text) if not t.brk else None
        if m:
            cut = t.start + len(m.group(1))
            toks.append(L.Tok(m.group(1), t.start, cut))
            toks.append(L.Tok(m.group(2), cut, t.end))
        else:
            toks.append(t)
    return norm, toks


def _num(tok: str, numbers: dict[str, float]) -> float | None:
    """Number from a digit token (``3``, ``2.5``, ``2-3`` -> upper bound) or a number word."""
    if re.fullmatch(r"\d+(?:\.\d+)?", tok):
        return float(tok)
    m = re.fullmatch(r"(\d+(?:\.\d+)?)-(\d+(?:\.\d+)?)", tok)
    if m:
        return max(float(m.group(1)), float(m.group(2)))
    for word, val in numbers.items():
        if tok == word:
            return float(val)
    return None


def _numbers(code: str) -> dict[str, float]:
    data = i18n.get_language(code).data
    raw = dict(data["lexicon"].get("numbers", {}))
    raw.update(data.get("romanized", {}).get("numbers", {}))
    if code != "en":
        raw.update({k: v for k, v in i18n.get_language("en").data["lexicon"]["numbers"].items() if k not in ("a", "an")})
    return {L.normalize_text(k): float(v) for k, v in raw.items()}


_cache: dict[tuple, "_MixedSet"] = {}


def _union_set(code: str, path: tuple[str, ...]) -> "_MixedSet":
    """Phrases for ``path`` (e.g. ``("yes",)``): the language's native lexicon (suffix-tolerant for
    Indic scripts) plus its romanized list and the English list (exact), so replies typed in Latin
    script or in English are understood in any session language."""
    key = (code, path)
    if key in _cache:
        return _cache[key]
    tag = ".".join(path)

    def lex_list(c: str, native: bool) -> list[str]:
        cur: Any = i18n.get_language(c).data["lexicon"] if native else i18n.get_language(c).data.get("romanized", {})
        for part in (path if native else path[-1:]):
            cur = cur.get(part, []) if isinstance(cur, dict) else []
        return list(cur) if isinstance(cur, list) else []

    native = L.PhraseSet.from_pairs(((tag, p) for p in lex_list(code, True)), prefix=L.is_prefix_language(code))
    latin_phrases = (lex_list(code, False) + lex_list("en", True)) if code != "en" else []
    latin = L.PhraseSet.from_pairs(((tag, p) for p in latin_phrases), prefix=False)
    _cache[key] = _MixedSet(native, latin)
    return _cache[key]


class _MixedSet(L.PhraseSet):
    """PhraseSet that matches native entries by prefix and Latin entries exactly."""

    def __init__(self, native: L.PhraseSet, latin: L.PhraseSet) -> None:
        super().__init__(entries=[], prefix=False)
        self._parts = (native, latin)
        self.entries = sorted(native.entries + latin.entries, key=lambda e: (-len(e.squashed), -len(e.tokens)))


def _matches(tokens: Sequence[L.Tok], pset: L.PhraseSet, resolve: bool = True) -> list[L.Match]:
    if isinstance(pset, _MixedSet):
        found: list[L.Match] = []
        for part in pset._parts:
            found += L.find_matches(tokens, part, resolve=False)
        if not resolve:
            return found
        found.sort(key=lambda m: (-m.weight, -(m.end - m.start), m.start))
        taken: list[L.Match] = []
        used: set[int] = set()
        for m in found:
            span = set(range(m.start, m.end))
            if span & used:
                continue
            taken.append(m)
            used |= span
        return sorted(taken, key=lambda m: m.start)
    return L.find_matches(tokens, pset, resolve=resolve)


def _char_spans(tokens: Sequence[L.Tok], ms: Iterable[L.Match]) -> list[tuple[int, int]]:
    """Character spans covered by matches (token indices differ between language passes)."""
    return [(tokens[m.start].start, tokens[m.end - 1].end) for m in ms]


def _hits(tokens: Sequence[L.Tok], start: int, end: int, spans: Sequence[tuple[int, int]] | None) -> bool:
    if not spans:
        return False
    a, b = tokens[start].start, tokens[end - 1].end
    return any(a < hi and lo < b for lo, hi in spans)


# ---------------------------------------------------------------------------
# Negation-aware symptom / concept matching
# ---------------------------------------------------------------------------
def _negation_phrases(code: str, romanized: bool) -> tuple[L.PhraseSet, str, int, L.PhraseSet]:
    lang = i18n.get_language(code)
    neg = lang.data["lexicon"]["negation"]
    if romanized:
        cues = L.PhraseSet.from_list(lang.data.get("romanized", {}).get("negations", []) or ["\u0000none"], key="cue")
        return cues, "after", int(neg.get("window", 3)), L.PhraseSet.from_list(["or"], key="cont")
    cues = L.lexicon_phrases(code, "negation", "cues")
    conts = L.PhraseSet.from_list(neg.get("continuers", []) or ["\u0000none"], key="cont", prefix=L.is_prefix_language(code))
    return cues, neg.get("position", "before"), int(neg.get("window", 3)), conts


def negated_flags(tokens: Sequence[L.Tok], matches: Sequence[L.Match], code: str, romanized: bool = False) -> list[bool]:
    """For each match, is it negated?  A cue negates the concept within ``window`` tokens on the
    cue's side (before for English, after for Indic), never across a clause break or a different
    concept, except through a continuer ("no fever *or* cough")."""
    if not matches:
        return []
    cues, position, window, conts = _negation_phrases(code, romanized)
    tag = ["o"] * len(tokens)
    for i, t in enumerate(tokens):
        if t.brk:
            tag[i] = "b"
    for m in L.find_matches(tokens, conts, resolve=False):
        for i in range(m.start, m.end):
            if tag[i] == "o":
                tag[i] = "n"          # continuer
    for idx, m in enumerate(matches):
        for i in range(m.start, m.end):
            tag[i] = f"s{idx}"
    for m in L.find_matches(tokens, cues):
        for i in range(m.start, m.end):
            if tag[i] in ("o", "n"):
                tag[i] = "c"          # cue
    flags = []
    step = -1 if position == "before" else 1
    for idx, m in enumerate(matches):
        j = (m.start - 1) if step < 0 else m.end
        budget, gap, neg = window, 0, False
        while 0 <= j < len(tokens):
            t = tag[j]
            if t == "b":
                break
            if t == "c":
                neg = True
                break
            if t == "n":
                pass
            elif t.startswith("s"):
                if gap > 0 and t != f"s{idx}":
                    break
                gap = 0
            else:
                gap += 1
                budget -= 1
                if budget < 0:
                    break
            j += step
        flags.append(neg)
    return flags


def _symptom_pass(text: str, code: str, romanized: bool) -> tuple[dict[str, bool], list[L.Tok], list[L.Match]]:
    _, toks = _prep(text, code)
    pset = L.symptom_phrases(code, romanized)
    ms = L.find_matches(toks, pset)
    flags = negated_flags(toks, ms, code, romanized)
    out: dict[str, bool] = {}
    for m, neg in zip(ms, flags):
        out.pop(m.key, None)          # latest explicit statement wins (and moves to the end)
        out[m.key] = not neg
    return out, toks, ms


def extract_symptoms(text: str, code: str, romanized: bool = False) -> dict[str, bool]:
    """``{canonical symptom: present?}`` for ``text`` (present=False means explicitly denied)."""
    result: dict[str, bool] = {}
    passes = [(code, romanized), (code, not romanized)] if code != "en" else []
    passes.append(("en", False))
    for c, rom in dict.fromkeys(passes):
        if c != "en" and rom and not i18n.get_language(c).data.get("romanized", {}).get("symptoms"):
            continue
        found, _, _ = _symptom_pass(text, c, rom)
        for key, present in found.items():
            result[key] = present or result.get(key, False)   # present wins across passes (caution)
    for key, base in IMPLIES.items():
        if result.get(key) and not result.get(base, False):
            result[base] = True
    return result


# ---------------------------------------------------------------------------
# Duration, severity, onset, temperature, age, sex, ...
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Duration:
    """How long symptoms have lasted.  ``n``/``unit`` keep what the patient said, ``hours`` is for rules."""

    hours: float
    n: float | None = None
    unit: str | None = None
    rel: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"hours": self.hours, "n": self.n, "unit": self.unit, "rel": self.rel}

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "Duration | None":
        if not d or d.get("hours") is None:
            return None
        return cls(float(d["hours"]), d.get("n"), d.get("unit"), d.get("rel"))


def parse_duration(text: str, code: str, bare_number_unit: str | None = None, ignore_years: float | None = None) -> Duration | None:
    """"2 days", "since yesterday", "இரண்டு நாட்களாக", "a few days".  ``bare_number_unit`` lets a
    lone number answer "how long?" (``"day"`` -> 3 means 3 days).  ``ignore_years`` skips an
    "N years" that is really the patient's age ("30 years old")."""
    _, toks = _prep(text, code)
    numbers = _numbers(code)
    lang = i18n.get_language(code).data["lexicon"]
    pairs = [(unit, w) for unit, ws in lang["units"].items() for w in ws]
    unit_set = L.PhraseSet.from_pairs(pairs, prefix=L.is_prefix_language(code), prefix_min=3)
    exact: list[tuple[str, str]] = [(u, w) for u, ws in i18n.get_language(code).data.get("romanized", {}).get("units", {}).items() for w in ws]
    if code != "en":
        exact += [(u, w) for u, ws in i18n.get_language("en").data["lexicon"]["units"].items() for w in ws]
    unit_matches = L.find_matches(toks, unit_set) + L.find_matches(toks, L.PhraseSet.from_pairs(exact))
    best: Duration | None = None
    for m in unit_matches:
        n = None
        for back in (1, 2):
            i = m.start - back
            if i >= 0 and not toks[i].brk:
                n = _num(toks[i].text, numbers)
                if n is not None:
                    break
        if n is None and m.end < len(toks) and not toks[m.end].brk:
            n = _num(toks[m.end].text, numbers) if re.fullmatch(r"\d+(\.\d+)?", toks[m.end].text) else None
        if n is not None and 0 < n < 1000:
            if m.key == "year" and ignore_years is not None and n == ignore_years:
                continue
            d = Duration(n * _HOURS[m.key], n, m.key)
            if best is None or d.hours > best.hours:
                best = d
    if best:
        return best
    rel_pairs = [(k, p) for k, ps in lang["relative"].items() for p in ps]
    rel_set = L.PhraseSet.from_pairs(rel_pairs, prefix=L.is_prefix_language(code))
    rel = L.find_matches(toks, rel_set)
    if not rel and code != "en":
        en_rel = [(k, p) for k, ps in i18n.get_language("en").data["lexicon"]["relative"].items() for p in ps]
        rel = L.find_matches(toks, L.PhraseSet.from_pairs(en_rel))
    if rel:
        key = max(rel, key=lambda m: _REL_HOURS[m.key]).key
        return Duration(_REL_HOURS[key], None, None, key)
    if bare_number_unit:
        for t in toks:
            n = _num(t.text, numbers)
            if n is not None and 0 < n < 1000:
                return Duration(n * _HOURS[bare_number_unit], n, bare_number_unit)
    return None


def format_duration(d: Duration | None, code: str) -> str:
    """Patient-language text such as "2 days" / "2 நாட்கள்" (uses ``templates.duration_fmt``)."""
    if d is None:
        return i18n.template(code, "unknown_value")
    unit, n = d.unit, d.n
    if unit is None or n is None:                     # relative phrase -> best-fitting unit
        h = d.hours
        unit, n = (("hour", max(1.0, round(h))) if h < 24 else ("day", round(h / 24)) if h < 24 * 14
                   else ("week", round(h / 168)) if h < 24 * 60 else ("month", round(h / 720)))
    if n == 1:
        return i18n.template(code, "duration_fmt1", unit)
    shown = str(int(n)) if float(n).is_integer() else f"{n:g}"
    return i18n.template(code, "duration_fmt", unit, n=shown)


def parse_severity(text: str, code: str, exclude: Sequence[tuple[int, int]] | None = None) -> str | None:
    """mild | moderate | severe; also "7 out of 10".  Several words -> the most severe (cautious)."""
    norm, toks = _prep(text, code)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:/|out of|of)\s*10\b", norm)
    if m:
        v = float(m.group(1))
        return "severe" if v >= 7 else "moderate" if v >= 4 else "mild"
    found: set[str] = set()
    for c in dict.fromkeys([code, "en"]):
        lex = i18n.get_language(c).data["lexicon"]["severity"]
        pset = L.PhraseSet.from_pairs(((k, w) for k, ws in lex.items() for w in ws), prefix=L.is_prefix_language(c) and c != "en")
        for mm in L.find_matches(toks, pset):
            if _hits(toks, mm.start, mm.end, exclude):
                continue
            found.add(mm.key)
    return max(found, key=SEVERITY_ORDER.get) if found else None


def parse_onset(text: str, code: str, exclude: Sequence[tuple[int, int]] | None = None) -> str | None:
    _, toks = _prep(text, code)
    for c in dict.fromkeys([code, "en"]):
        lex = i18n.get_language(c).data["lexicon"]["onset"]
        pset = L.PhraseSet.from_pairs(((k, w) for k, ws in lex.items() for w in ws), prefix=L.is_prefix_language(c) and c != "en")
        for mm in L.find_matches(toks, pset):
            if _hits(toks, mm.start, mm.end, exclude):
                continue
            return mm.key
    return None


def parse_temperature(text: str, code: str, bare: bool = False) -> float | None:
    """Body temperature in °C.  Needs a unit/word near the number unless ``bare`` (answering the
    temperature question).  Plausibility: 34-43 °C or 93-109 °F."""
    _, toks = _prep(text, code)
    words = set()
    for c in dict.fromkeys([code, "en"]):
        words |= {w for p in i18n.get_language(c).data["lexicon"].get("temperature", []) for w in L.words(p)}
    for i, t in enumerate(toks):
        if not re.fullmatch(r"\d+(?:\.\d+)?", t.text):
            continue
        v = float(t.text)
        near = {x.text for x in toks[max(0, i - 3):i + 3]}
        has_word = bool(near & words) or any(x.text.startswith(("fahr", "celsi")) for x in toks[max(0, i - 3):i + 3])
        if not (has_word or bare):
            continue
        if 34 <= v <= 43:
            return round(v, 1)
        if 93 <= v <= 109:
            return round((v - 32) * 5 / 9, 1)
    return None


def parse_age(text: str, code: str, bare: bool = False, exclude: Sequence[tuple[int, int]] | None = None) -> float | None:
    """Age in years (months -> fraction).  In free text an explicit age word is required
    ("30 years old", "வயது 30"); ``bare`` accepts a lone number (answering the age question)."""
    _, toks = _prep(text, code)
    numbers = {w: v for w, v in _numbers(code).items() if w not in ("a", "an")}     # "a 30 year old"
    lex = i18n.get_language(code).data["lexicon"]["age"]
    en_lex = i18n.get_language("en").data["lexicon"]["age"]
    prefix = L.is_prefix_language(code)
    month_set = L.PhraseSet.from_list(lex["months"] + (en_lex["months"] if code != "en" else []), key="m", prefix=False)
    marker_set = L.PhraseSet.from_list(lex["markers"], key="a", prefix=prefix)
    rom_markers = i18n.get_language(code).data.get("romanized", {}).get("age_markers", [])
    en_marker_set = L.PhraseSet.from_list(en_lex["markers"] + ["old"] + rom_markers, key="a")
    month_ms, marker_ms, en_ms = (L.find_matches(toks, s, resolve=False) for s in (month_set, marker_set, en_marker_set))
    # month units written directly after the number ("6 months", "6 மாதம்") are also accepted when asked
    unit_months = L.PhraseSet.from_list(i18n.get_language(code).data["lexicon"]["units"]["month"] + ["month", "months"], key="m", prefix=prefix)
    unit_ms = L.find_matches(toks, unit_months, resolve=False)
    cands: list[tuple[int, float]] = []
    for i, t in enumerate(toks):
        n = _num(t.text, numbers) if not t.brk else None
        if n is None or _hits(toks, i, i + 1, exclude):
            continue
        if any(m.start == i + 1 for m in month_ms) or (bare and any(m.start == i + 1 for m in unit_ms)):
            cands.append((i, n / 12.0))
            continue
        after = any(m.start == i + 1 or m.start == i + 2 for m in marker_ms + en_ms)
        before = any(m.end == i or m.end == i - 1 for m in marker_ms + en_ms)
        if after or before or bare:
            if _AGE_RANGE[0] <= n <= _AGE_RANGE[1]:
                cands.append((i, n))
    return round(cands[0][1], 2) if cands else None


def parse_sex(text: str, code: str, answering: bool = False) -> str | None:
    """female | male | None (also None when both are mentioned).  Single letters count only when answering."""
    _, toks = _prep(text, code)
    votes: set[str] = set()
    for c in dict.fromkeys([code, "en"]):
        lex = i18n.get_language(c).data["lexicon"]["sex"]
        pairs = [(k, w) for k, ws in lex.items() for w in ws if answering or len(L.normalize_text(w)) > 1]
        pset = L.PhraseSet.from_pairs(pairs, prefix=L.is_prefix_language(c) and c != "en")
        votes |= {m.key for m in L.find_matches(toks, pset)}
    if code != "en":
        rom_data = i18n.get_language(code).data.get("romanized", {})
        pset = L.PhraseSet.from_pairs((k, w) for k in ("female", "male") for w in rom_data.get(k, []))
        votes |= {m.key for m in L.find_matches(toks, pset)}
    return next(iter(votes)) if len(votes) == 1 else None


def parse_pregnancy(text: str, code: str) -> bool | None:
    _, toks = _prep(text, code)
    for c, rom in dict.fromkeys([(code, False), (code, True), ("en", False)]):
        words = i18n.get_language(c).data["lexicon"]["pregnancy_words"] if not rom else []
        if not words:
            continue
        ms = L.find_matches(toks, L.PhraseSet.from_list(words, key="p", prefix=L.is_prefix_language(c) and c != "en"))
        if ms:
            return not negated_flags(toks, ms, c)[0]
    return None


def parse_conditions(text: str, code: str) -> tuple[list[str], bool]:
    """(present chronic conditions, said_none).  Negated mentions ("no diabetes") are dropped."""
    _, toks = _prep(text, code)
    found: dict[str, bool] = {}
    for c in dict.fromkeys([code, "en"]):
        lex = i18n.get_language(c).data["lexicon"]["conditions"]
        pset = L.PhraseSet.from_pairs(((k, w) for k, ws in lex.items() for w in ws), prefix=L.is_prefix_language(c) and c != "en")
        ms = L.find_matches(toks, pset)
        for m, neg in zip(ms, negated_flags(toks, ms, c)):
            found[m.key] = found.get(m.key, False) or not neg
    present = [k for k, v in found.items() if v]
    said_none = False
    if not present:
        none_set = _union_set(code, ("none_words",))
        nm = _matches(toks, none_set)
        said_none = bool(nm) or bool(found)                      # "no diabetes" -> nothing present
        said_none = said_none and (bool(nm) or any(not v for v in found.values()))
    return present, said_none


def detect_third_person(text: str, code: str) -> bool:
    _, toks = _prep(text, code)
    phrases = list(i18n.get_language(code).data["lexicon"]["third_person"])
    if code != "en":
        phrases += [p for p in i18n.get_language("en").data["lexicon"]["third_person"] if p not in ("he is", "she is")]
    return bool(L.find_matches(toks, L.PhraseSet.from_list(phrases, key="t", prefix=L.is_prefix_language(code) and code != "en")))


# ---------------------------------------------------------------------------
# Whole-utterance extraction
# ---------------------------------------------------------------------------
@dataclass
class Extraction:
    """Facts found in one utterance.  Absent values are ``None`` / empty (never guessed)."""

    symptoms: dict[str, bool] = field(default_factory=dict)       # canonical -> present?
    duration: Duration | None = None
    severity: str | None = None
    onset: str | None = None
    age: float | None = None
    sex: str | None = None
    pregnant: bool | None = None
    conditions: list[str] = field(default_factory=list)
    temperature_c: float | None = None
    third_person: bool = False

    def present(self) -> list[str]:
        return [k for k, v in self.symptoms.items() if v]

    def denied(self) -> list[str]:
        return [k for k, v in self.symptoms.items() if not v]

    def to_dict(self) -> dict[str, Any]:
        return {
            "symptoms": dict(self.symptoms), "duration": self.duration.to_dict() if self.duration else None,
            "severity": self.severity, "onset": self.onset, "age": self.age, "sex": self.sex,
            "pregnant": self.pregnant, "conditions": list(self.conditions),
            "temperature_c": self.temperature_c, "third_person": self.third_person,
        }


def extract(text: str, code: str, romanized: bool = False) -> Extraction:
    """Run every rule-based extractor over ``text``."""
    ex = Extraction()
    ex.symptoms = extract_symptoms(text, code, romanized)
    # words that belong to a symptom phrase ("high fever", "तेज़ बुखार") are not severity/onset cues
    consumed: list[tuple[int, int]] = []
    for c, rom in dict.fromkeys([(code, romanized), (code, not romanized), ("en", False)]):
        if c != "en" and rom and not i18n.get_language(c).data.get("romanized", {}).get("symptoms"):
            continue
        _, toks, ms = _symptom_pass(text, c, rom)
        consumed += _char_spans(toks, ms)
    ex.third_person = detect_third_person(text, code)
    ex.age = parse_age(text, code, exclude=consumed)
    ex.duration = parse_duration(text, code, ignore_years=ex.age)
    ex.severity = parse_severity(text, code, consumed)
    ex.onset = parse_onset(text, code, consumed)
    ex.temperature_c = parse_temperature(text, code)
    ex.sex = parse_sex(text, code)
    ex.pregnant = parse_pregnancy(text, code)
    ex.conditions, _ = parse_conditions(text, code)
    return ex


def merge_extractions(primary: Extraction, extra: Extraction | None) -> Extraction:
    """Union of rule facts and LLM facts.  For symptoms *present wins* (escalate when unsure);
    scalar fields keep the rule value and only fill gaps from ``extra``."""
    if extra is None:
        return primary
    out = Extraction(**{k: getattr(primary, k) for k in primary.__dataclass_fields__})
    out.symptoms = dict(primary.symptoms)
    for k, v in extra.symptoms.items():
        out.symptoms[k] = bool(out.symptoms.get(k, False) or v)
    for name in ("duration", "severity", "onset", "age", "sex", "pregnant", "temperature_c"):
        if getattr(out, name) is None:
            setattr(out, name, getattr(extra, name))
    out.conditions = sorted(set(primary.conditions) | set(extra.conditions))
    out.third_person = primary.third_person or extra.third_person
    return out


def extraction_from_llm(payload: dict[str, Any] | None) -> Extraction | None:
    """Validate an LLM JSON payload against the closed vocabulary.  Unknown labels are dropped
    (a model may not invent symptoms, conditions or enum values)."""
    if not isinstance(payload, dict):
        return None
    valid_symptoms = set(i18n.get_language("en").data["symptoms"])
    valid_conditions = set(i18n.get_language("en").data["lexicon"]["conditions"])
    ex = Extraction()
    for item in payload.get("symptoms") or []:
        if isinstance(item, dict) and item.get("name") in valid_symptoms:
            ex.symptoms[item["name"]] = bool(item.get("present", True))
        elif isinstance(item, str) and item in valid_symptoms:
            ex.symptoms[item] = True
    hours = payload.get("duration_hours")
    if isinstance(hours, (int, float)) and 0 < hours < 24 * 365 * 60:
        ex.duration = Duration(float(hours))
    if payload.get("severity") in SEVERITY_ORDER:
        ex.severity = payload["severity"]
    if payload.get("onset") in ("sudden", "gradual"):
        ex.onset = payload["onset"]
    age = payload.get("age_years")
    if isinstance(age, (int, float)) and _AGE_RANGE[0] <= age <= _AGE_RANGE[1]:
        ex.age = float(age)
    if payload.get("sex") in ("female", "male"):
        ex.sex = payload["sex"]
    if isinstance(payload.get("pregnant"), bool):
        ex.pregnant = payload["pregnant"]
    ex.conditions = [c for c in payload.get("conditions") or [] if c in valid_conditions]
    temp = payload.get("temperature_c")
    if isinstance(temp, (int, float)) and 34 <= temp <= 43:
        ex.temperature_c = float(temp)
    return ex


# ---------------------------------------------------------------------------
# Answers to dialogue questions
# ---------------------------------------------------------------------------
@dataclass
class Answer:
    """Parsed reply to one question.  ``kind``: yes | no | skip | finish | value | none | unclear."""

    kind: str
    value: Any = None


def _control_word(text: str, code: str) -> str | None:
    """finish | skip | yes | no -- whichever the reply expresses (finish > skip > earliest yes/no)."""
    _, toks = _prep(text, code)
    best: list[tuple[int, int, str]] = []
    for key in ("finish", "skip", "yes", "no"):
        for m in _matches(toks, _union_set(code, (key,)), resolve=False):
            best.append((m.start, -m.weight, key))
    if not best:
        return None
    keys = {k for _, _, k in best}
    for k in ("finish", "skip"):
        if k in keys:
            return k
    # resolve overlaps by weight, then take the earliest remaining yes/no
    spans: list[tuple[int, int, int, str]] = []
    for start, negw, key in sorted(best, key=lambda x: (x[1], x[0])):
        spans.append((start, start, -negw, key))
    taken, used = [], set()
    for start, _, w, key in sorted(spans, key=lambda x: -x[2]):
        if start in used:
            continue
        used.add(start)
        taken.append((start, key))
    return min(taken)[1] if taken else None


def _has_single_word_answer(text: str, code: str) -> bool:
    """True when a one-word yes/no (``yes``, ``no``, ``ஆம்``...) occurs in ``text``."""
    _, toks = _prep(text, code)
    return any(m.end - m.start == 1 for key in ("yes", "no") for m in _matches(toks, _union_set(code, (key,)), resolve=False))


def parse_answer(qtype: str, text: str, code: str, romanized: bool = False) -> Answer:
    """Interpret ``text`` as the reply to a question of type ``qtype``."""
    text = (text or "").strip()
    if not text:
        return Answer("unclear")
    ctl = _control_word(text, code)
    if ctl in ("finish", "skip"):
        return Answer(ctl)
    if qtype == "yesno":
        if ctl in ("yes", "no"):
            if any(ch.isdigit() for ch in ascii_digits(text)) and not _has_single_word_answer(text, code):
                return Answer("unclear")        # "I am 34 years old": a pronoun phrase plus a number is not an answer
            return Answer(ctl)
        return Answer("unclear")
    if qtype == "severity":
        sev = parse_severity(text, code)
        return Answer("value", sev) if sev else Answer("unclear")
    if qtype == "duration":
        d = parse_duration(text, code, bare_number_unit="day")
        return Answer("value", d) if d else Answer("unclear")
    if qtype == "age":
        age = parse_age(text, code, bare=True)
        return Answer("value", age) if age is not None else Answer("unclear")
    if qtype == "sex":
        sex = parse_sex(text, code, answering=True)
        return Answer("value", sex) if sex else Answer("unclear")
    if qtype == "temperature":
        t = parse_temperature(text, code, bare=True)
        if t is not None:
            return Answer("value", t)
        return Answer("no") if ctl == "no" else Answer("unclear")
    if qtype == "number":
        _, toks = _prep(text, code)
        numbers = _numbers(code)
        for tok in toks:
            n = _num(tok.text, numbers)
            if n is not None:
                return Answer("value", n)
        return Answer("unclear")
    if qtype == "conditions":
        present, said_none = parse_conditions(text, code)
        if present:
            return Answer("value", present)
        if said_none or ctl == "no":
            return Answer("none", [])
        return Answer("unclear")
    # free text (symptoms, medications, allergies)
    if ctl == "no":
        return Answer("none", [])
    return Answer("value", text)
