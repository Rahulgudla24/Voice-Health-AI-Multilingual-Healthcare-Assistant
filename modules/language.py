"""Text normalisation, Unicode-aware tokenising, phrase matching and language detection.

* ``normalize_text`` makes ASR output and typed text comparable (NFC, zero-width characters,
  Malayalam chillus, case).
* ``tokenize`` keeps Indic vowel signs inside words (``\\w`` would split them) and inserts
  *clause-break* tokens so negation never leaks across "but"/commas.
* ``PhraseSet`` / ``find_matches`` do longest-match phrase lookup.  Indic words carry case
  suffixes, so for non-English lexicons a token may *start with* a lexicon token.
* ``detect_text_language`` combines Unicode script ranges (native text) with per-language
  romanised marker words (Tanglish/Hinglish/…); an optional LLM callback is the last resort.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Callable, Iterable, Sequence

from modules import i18n

# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------
_CHILLU = {  # legacy "consonant + virama + ZWJ" -> atomic chillu (Malayalam)
    "ണ്‍": "ൺ", "ന്‍": "ൻ", "ര്‍": "ർ",
    "ല്‍": "ൽ", "ള്‍": "ൾ", "ക്‍": "ൿ",
}
_CLAUSE_PUNCT = set(",;.?!।॥\n|:()")


def normalize_text(text: str | None) -> str:
    """Canonical form used for all matching (not for display)."""
    s = unicodedata.normalize("NFC", text or "")
    for old, new in _CHILLU.items():
        s = s.replace(old, new)
    s = s.replace("‌", "").replace("‍", "").replace("’", "'").replace("‘", "'")
    s = s.replace(" ", " ").lower()
    return " ".join(s.split("\t")).strip()


@dataclass(frozen=True)
class Tok:
    """A token with its character span in the normalised string.  ``brk`` marks a clause break."""

    text: str
    start: int
    end: int
    brk: bool = False


def _is_word_char(ch: str) -> bool:
    return unicodedata.category(ch)[0] in "LMN"


def tokenize(norm: str, break_words: Iterable[str] = ()) -> list[Tok]:
    """Split ``norm`` into word tokens and clause-break markers."""
    breaks = {w.strip() for w in break_words if w.strip() and " " not in w.strip()}
    toks: list[Tok] = []
    i, n = 0, len(norm)
    while i < n:
        ch = norm[i]
        if _is_word_char(ch):
            j = i + 1
            while j < n:
                c = norm[j]
                if _is_word_char(c):
                    j += 1
                elif c in "'-." and j + 1 < n and _is_word_char(norm[j + 1]) and (c != "." or (norm[j - 1].isdigit() and norm[j + 1].isdigit())):
                    j += 1
                else:
                    break
            word = norm[i:j]
            toks.append(Tok("|" if word in breaks else word, i, j, word in breaks))
            i = j
        else:
            if ch in _CLAUSE_PUNCT and toks and not toks[-1].brk:
                toks.append(Tok("|", i, i + 1, True))
            i += 1
    return toks


def words(text: str) -> list[str]:
    """Convenience: normalised word tokens without break markers."""
    return [t.text for t in tokenize(normalize_text(text)) if not t.brk]


# ---------------------------------------------------------------------------
# Phrase matching
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Entry:
    key: str
    tokens: tuple[str, ...]
    squashed: str


@dataclass(frozen=True)
class Match:
    key: str
    start: int   # token index
    end: int     # exclusive token index
    weight: int  # length of the matched lexicon phrase (for longest-match resolution)


def _entry(key: str, phrase: str) -> Entry | None:
    toks = tuple(t.text for t in tokenize(normalize_text(phrase)) if not t.brk)
    if not toks:
        return None
    return Entry(key, toks, "".join(toks))


@dataclass
class PhraseSet:
    """Compiled list of (key, phrase) pairs."""

    entries: list[Entry] = field(default_factory=list)
    prefix: bool = False
    prefix_min: int = 3       # shortest lexicon token that may match as a prefix of a longer word

    @classmethod
    def from_pairs(cls, pairs: Iterable[tuple[str, str]], prefix: bool = False, prefix_min: int = 3) -> "PhraseSet":
        seen: set[tuple[str, tuple[str, ...]]] = set()
        entries: list[Entry] = []
        for key, phrase in pairs:
            e = _entry(key, phrase)
            if e and (e.key, e.tokens) not in seen:
                seen.add((e.key, e.tokens))
                entries.append(e)
        entries.sort(key=lambda e: (-len(e.squashed), -len(e.tokens)))
        return cls(entries, prefix, prefix_min)

    @classmethod
    def from_list(cls, phrases: Iterable[str], key: str = "x", prefix: bool = False, prefix_min: int = 3) -> "PhraseSet":
        return cls.from_pairs(((key, p) for p in phrases), prefix, prefix_min)


# Dropped when the word inflects: Malayalam anusvara, Tamil "ம்", and any final Tamil pulli / Malayalam virama
# (காய்ச்சல் + உம் -> காய்ச்சலும், "fever and").
_FINAL_SIGNS = ("\u0d02", "\u0bae\u0bcd", "\u0bcd", "\u0d4d")


def _stem(v: str) -> str:
    for sign in _FINAL_SIGNS:
        if v.endswith(sign):
            return v[: -len(sign)]
    return v


def _tok_match(text: str, v: str, prefix: bool, prefix_min: int = 3) -> bool:
    if text == v:
        return True
    if not prefix or len(v) < prefix_min:
        return False
    if text.startswith(v):
        return True
    stem = _stem(v)          # ശ്വാസതടസ്സം -> ശ്വാസതടസ്സവും, சிரமம் -> சிரமத்தில்
    return stem != v and len(stem) >= 4 and text.startswith(stem)


def find_matches(tokens: Sequence[Tok], pset: PhraseSet, *, resolve: bool = True) -> list[Match]:
    """All lexicon matches in ``tokens``.  With ``resolve`` overlaps are removed, longest first."""
    found: list[Match] = []
    n = len(tokens)
    for entry in pset.entries:
        k = len(entry.tokens)
        for i in range(n - k + 1):
            window = tokens[i:i + k]
            if any(t.brk for t in window):
                continue
            if all(_tok_match(window[j].text, entry.tokens[j], pset.prefix, pset.prefix_min) for j in range(k)):
                found.append(Match(entry.key, i, i + k, len(entry.squashed)))
        # tolerate spacing differences: "தலை வலி" vs "தலைவலி" (ASR often splits/merges words)
        if len(entry.squashed) >= 4:
            for i in range(n):
                if tokens[i].brk:
                    continue
                acc = ""
                for m in range(i, min(n, i + 4)):
                    if tokens[m].brk:
                        break
                    prev, acc = acc, acc + tokens[m].text
                    if prev and not entry.squashed.startswith(prev):
                        break
                    whole = acc == entry.squashed or (pset.prefix and len(entry.squashed) >= pset.prefix_min
                                                      and acc.startswith(entry.squashed) and len(prev) < len(entry.squashed))
                    if whole:
                        if m - i + 1 != k:
                            found.append(Match(entry.key, i, m + 1, len(entry.squashed)))
                        break
    if not resolve:
        return found
    found.sort(key=lambda m: (-m.weight, -(m.end - m.start), m.start))
    taken: list[Match] = []
    used: set[int] = set()
    for m in found:
        span = set(range(m.start, m.end))
        if span & used:
            continue
        taken.append(m)
        used |= span
    return sorted(taken, key=lambda m: m.start)


def has_phrase(text: str, phrases: Iterable[str], *, prefix: bool = False) -> bool:
    """True if any phrase occurs in ``text`` (after normalisation)."""
    toks = tokenize(normalize_text(text))
    return bool(find_matches(toks, PhraseSet.from_list(phrases, prefix=prefix), resolve=False))


# ---------------------------------------------------------------------------
# Lexicon access
# ---------------------------------------------------------------------------
def is_prefix_language(code: str) -> bool:
    """Indic languages attach suffixes to words, so lexicon tokens match as prefixes."""
    return i18n.get_language(code).script != "Latin"


@lru_cache(maxsize=32)
def symptom_phrases(code: str, romanized: bool = False) -> PhraseSet:
    """Phrase set mapping surface forms to canonical symptom labels."""
    lang = i18n.get_language(code)
    pairs: list[tuple[str, str]] = []
    if romanized:
        for key, variants in lang.data.get("romanized", {}).get("symptoms", {}).items():
            pairs += [(key, v) for v in variants]
        return PhraseSet.from_pairs(pairs, prefix=True, prefix_min=5)
    for key, entry in lang.data["symptoms"].items():
        pairs.append((key, entry["display"]))
        pairs += [(key, v) for v in entry["variants"]]
    return PhraseSet.from_pairs(pairs, prefix=is_prefix_language(code))


@lru_cache(maxsize=64)
def lexicon_phrases(code: str, *path: str) -> PhraseSet:
    """Phrase set for a lexicon list such as ``("yes",)`` or ``("severity", "mild")``."""
    cur = i18n.get_language(code).data["lexicon"]
    for part in path:
        cur = cur[part]
    return PhraseSet.from_list(cur, key=".".join(path), prefix=is_prefix_language(code))


def lexicon_list(code: str, *path: str) -> list[str]:
    cur = i18n.get_language(code).data["lexicon"]
    for part in path:
        cur = cur.get(part, []) if isinstance(cur, dict) else []
    return list(cur) if isinstance(cur, (list, tuple)) else []


def break_words(code: str) -> list[str]:
    """Single words (not punctuation) that end a clause, e.g. "but"."""
    return [b.strip() for b in lexicon_list(code, "clause_break")
            if b.strip() and all(_is_word_char(c) for c in b.strip())]


# ---------------------------------------------------------------------------
# Script handling
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _script_table() -> tuple[tuple[int, int, str], ...]:
    rows = []
    for lang in i18n.load_languages().values():
        rows += [(lo, hi, lang.script) for lo, hi in lang.ranges]
    return tuple(rows)


@lru_cache(maxsize=4096)
def script_of(ch: str) -> str | None:
    cp = ord(ch)
    for lo, hi, name in _script_table():
        if lo <= cp <= hi:
            return name
    return None


@lru_cache(maxsize=1)
def _script_to_lang() -> dict[str, str]:
    return {l.script: c for c, l in i18n.load_languages().items()}


def script_counts(text: str) -> Counter:
    """Count letters per script (digits/punctuation/vowel signs are ignored)."""
    return Counter(s for ch in text if ch.isalpha() and (s := script_of(ch)))


def script_ratio(text: str, code: str) -> float:
    """Share of letters in ``text`` written in the script of language ``code``."""
    counts = script_counts(text)
    total = sum(counts.values())
    return counts.get(i18n.get_language(code).script, 0) / total if total else 0.0


def in_script(text: str, code: str, *, romanized: bool = False, min_ratio: float | None = None) -> bool:
    """Self-check for generated text: is ``text`` mostly in the expected script?

    Native Indic text may contain Latin acronyms/numbers (ORS, 108), hence a 0.6 threshold; English
    and romanised text must be almost purely Latin.
    """
    if not any(ch.isalpha() for ch in text):
        return False
    target = "en" if romanized else code
    default = 0.9 if i18n.get_language(target).script == "Latin" else 0.6
    return script_ratio(text, target) >= (min_ratio if min_ratio is not None else default)


# ---------------------------------------------------------------------------
# Language detection
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Detection:
    """Result of text language detection."""

    code: str | None
    confidence: float
    source: str                 # script | romanized | english | llm | none
    romanized: bool = False
    mixed: bool = False         # code-mixed (e.g. Tamil + English words)


INIT_MIN_CONFIDENCE = 0.60
SWITCH_MIN_CONFIDENCE = 0.80


@lru_cache(maxsize=32)
def _marker_sets(code: str) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    rom = i18n.get_language(code).data.get("romanized", {})
    strong = frozenset(w for p in rom.get("markers", []) for w in words(p))
    weak = frozenset(w for p in rom.get("weak_markers", []) for w in words(p))
    sym = frozenset(w for variants in rom.get("symptoms", {}).values() for p in variants for w in words(p))
    return strong, weak, sym


def detect_text_language(text: str, llm_detect: Callable[[str], tuple[str, bool] | None] | None = None) -> Detection:
    """Detect the language of typed/transcribed ``text`` (no state, no manual selection)."""
    norm = normalize_text(text)
    counts = script_counts(norm)
    latin = counts.get("Latin", 0)
    native = {s: c for s, c in counts.items() if s != "Latin"}
    native_total = sum(native.values())
    if native_total and (native_total >= 2 or not latin):
        top_script, top = max(native.items(), key=lambda kv: kv[1])
        share = top / (native_total + latin)
        if share >= 0.25:
            others = [c for s, c in native.items() if s != top_script]
            mixed = latin > 0 or any(c >= 0.3 * top for c in others)
            return Detection(_script_to_lang()[top_script], min(0.98, 0.88 + 0.1 * share), "script", False, mixed)
    toks = [t for t in words(norm) if not t.isdigit()]
    if not toks:
        return Detection(None, 0.0, "none")
    en_markers = _marker_sets("en")[0]
    en_hits = sum(1 for t in set(toks) if t in en_markers)
    best_code, best_score = None, 0.0
    for code in i18n.supported_codes():
        if code == "en":
            continue
        strong, weak, sym = _marker_sets(code)
        score = sum(2.0 for t in set(toks) if t in strong) + sum(0.5 for t in set(toks) if t in weak) \
            + sum(1.5 for t in set(toks) if t in sym and t not in strong)
        if score > best_score:
            best_code, best_score = code, score
    mixed = en_hits >= 2
    if best_code and (best_score >= 2 and best_score >= 0.9 * en_hits or (best_score >= 1.5 and en_hits == 0)):
        conf = min(0.97, 0.5 + 0.1 * best_score) if en_hits == 0 else min(0.95, 0.55 + 0.08 * best_score)
        return Detection(best_code, conf, "romanized", True, mixed)
    if en_hits:
        return Detection("en", min(0.95, 0.3 + 0.15 * en_hits), "english")
    if llm_detect is not None and len(toks) >= 3:
        try:
            got = llm_detect(norm)
        except Exception:  # noqa: BLE001 - an unavailable LLM must never break detection
            got = None
        if got and i18n.is_supported(got[0]):
            return Detection(got[0], 0.7, "llm", bool(got[1]))
    en_symptom_hit = bool(find_matches(tokenize(norm), symptom_phrases("en"), resolve=False))
    return Detection("en", 0.5, "english") if en_symptom_hit else Detection(None, 0.0, "none")


def resolve_language(current: str | None, current_romanized: bool, locked: bool, det: Detection) -> tuple[str, bool, bool]:
    """Combine session state with a new detection.

    Returns ``(language, romanized, changed)``.  A manual override (``locked``) always wins; a
    different language must be detected with high confidence to replace the session language, so
    short replies like "yes" or "2 days" never flip it.
    """
    if current is None:
        if det.code and det.confidence >= INIT_MIN_CONFIDENCE:
            return det.code, det.romanized, False
        return (det.code if det.code and det.confidence >= 0.4 else "en"), det.romanized, False
    if locked or det.code is None:
        return current, current_romanized, False
    if det.code == current:
        return current, (det.romanized if det.confidence >= INIT_MIN_CONFIDENCE else current_romanized), False
    if det.confidence >= SWITCH_MIN_CONFIDENCE:
        return det.code, det.romanized, True
    return current, current_romanized, False
