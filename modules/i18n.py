"""Language data loader and text lookup.

Adding a language is a **data-only change**: drop ``data/languages/<code>.json`` (same keys as
``en.json``) into the folder.  Nothing in the code lists language codes.

Safety-critical strings (disclaimer, emergency text, risk labels) live in the ``templates``
section of each file and are returned verbatim; they never pass through an LLM.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

from config import DATA_DIR

LANG_DIR = DATA_DIR / "languages"
DEFAULT_LANGUAGE = "en"
_PLACEHOLDER = re.compile(r"\{(\w+)\}")


@dataclass(frozen=True)
class Language:
    """One language definition loaded from ``data/languages/<code>.json``."""

    code: str
    name: str
    native: str
    script: str
    ranges: tuple[tuple[int, int], ...]
    whisper: str
    tts: str
    html_lang: str
    data: dict[str, Any]

    def in_script(self, ch: str) -> bool:
        cp = ord(ch)
        return any(lo <= cp <= hi for lo, hi in self.ranges)


def _parse_ranges(items: list[str]) -> tuple[tuple[int, int], ...]:
    out = []
    for item in items:
        lo, _, hi = item.partition("-")
        out.append((int(lo, 16), int(hi or lo, 16)))
    return tuple(out)


@lru_cache(maxsize=1)
def load_languages() -> dict[str, Language]:
    """Load every ``*.json`` file in ``data/languages`` (English first, then alphabetical)."""
    langs: dict[str, Language] = {}
    for path in sorted(LANG_DIR.glob("*.json")):
        data = json.loads(path.read_text("utf-8"))
        m = data["meta"]
        langs[m["code"]] = Language(
            code=m["code"], name=m["name"], native=m["native"], script=m["script"],
            ranges=_parse_ranges(m["ranges"]), whisper=m["whisper"], tts=m["tts"],
            html_lang=m["html_lang"], data=data,
        )
    if DEFAULT_LANGUAGE not in langs:
        raise RuntimeError("data/languages/en.json is required")
    ordered = {DEFAULT_LANGUAGE: langs.pop(DEFAULT_LANGUAGE)}
    ordered.update(sorted(langs.items()))
    return ordered


def supported_codes() -> list[str]:
    return list(load_languages())


def normalize_language(code: Any) -> str:
    """Return ``code`` if supported, else the default language."""
    return code if isinstance(code, str) and code in load_languages() else DEFAULT_LANGUAGE


def is_supported(code: Any) -> bool:
    return isinstance(code, str) and code in load_languages()


def get_language(code: Any) -> Language:
    return load_languages()[normalize_language(code)]


def language_name(code: Any) -> str:
    return get_language(code).name


def languages_public() -> dict[str, dict[str, str]]:
    """Light-weight description of every language for the API/UI."""
    return {c: {"name": l.name, "native": l.native, "whisper": l.whisper, "tts": l.tts, "lang": l.html_lang, "script": l.script}
            for c, l in load_languages().items()}


# ---------------------------------------------------------------------------
# Text lookup
# ---------------------------------------------------------------------------
def fill(template: str, params: dict[str, Any] | None = None) -> str:
    """Replace ``{name}`` placeholders; unknown placeholders are left untouched (never raises)."""
    if not params:
        return template
    return _PLACEHOLDER.sub(lambda m: str(params.get(m.group(1), m.group(0))), template)


def _dig(data: dict[str, Any], path: tuple[str, ...]) -> Any:
    cur: Any = data
    for part in path:
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _lookup(lang: str, section: str, *path: str) -> str | None:
    for code in (normalize_language(lang), DEFAULT_LANGUAGE):
        val = _dig(load_languages()[code].data, (section, *path))
        if isinstance(val, str):
            return val
    return None


def ui(lang: str, key: str, **params: Any) -> str:
    """UI label, falling back to English then to the key itself."""
    return fill(_lookup(lang, "ui", key) or key, params)


def template(lang: str, *path: str, **params: Any) -> str:
    """Static safety/response template, e.g. ``template('ta', 'level', 'High')``."""
    return fill(_lookup(lang, "templates", *path) or ".".join(path), params)


def template_list(lang: str, *path: str, **params: Any) -> list[str]:
    """Static list template (e.g. the next-step checklist), English as fallback."""
    for code in (normalize_language(lang), DEFAULT_LANGUAGE):
        val = _dig(load_languages()[code].data, ("templates", *path))
        if isinstance(val, list):
            return [fill(str(x), params) for x in val]
    return []


def reason(lang: str, code: str, **params: Any) -> str:
    return fill(_lookup(lang, "reasons", code) or code, params)


def kb_text(lang: str, key: str) -> str:
    return _lookup(lang, "kb", key) or key


def question_text(lang: str, qid: str) -> str:
    """Localised question text.  ``qid`` contains dots, so it is a flat key."""
    for code in (normalize_language(lang), DEFAULT_LANGUAGE):
        val = load_languages()[code].data.get("questions", {}).get(qid)
        if val:
            return val
    return qid


def ui_bundle(lang: str) -> dict[str, str]:
    """All UI strings for ``lang`` (English fills any gap) plus the flat template keys the UI needs."""
    base = dict(load_languages()[DEFAULT_LANGUAGE].data["ui"])
    base.update(get_language(lang).data["ui"])
    return base


def symptom_display(lang: str, canonical: str) -> str:
    """Patient-facing name of a canonical symptom label."""
    for code in (normalize_language(lang), DEFAULT_LANGUAGE):
        entry = load_languages()[code].data["symptoms"].get(canonical)
        if entry:
            return entry["display"]
    return canonical


def join_list(lang: str, items: list[str]) -> str:
    """Join display items with a comma (works for every supported script)."""
    return ", ".join(i for i in items if i)


# ---------------------------------------------------------------------------
# Completeness checking (used by tests and `flask check-languages`)
# ---------------------------------------------------------------------------
def _leaf_paths(obj: Any, prefix: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _leaf_paths(v, prefix + (k,))
    else:
        yield prefix


_STRUCTURAL = ("ui", "templates", "reasons", "kb", "questions")
# lexicon entries that are dicts whose *keys* are part of the schema (the others map words to values)
_LEXICON_SCHEMA_DICTS = ("units", "severity", "onset", "sex", "age", "negation", "relative", "conditions")


def schema_signature(data: dict[str, Any]) -> set[str]:
    """Dotted key paths every language file must provide (values are not compared)."""
    sig: set[str] = {"asr_prompt"} if data.get("asr_prompt") else set()
    for section in _STRUCTURAL:
        sig |= {".".join((section, *p)) for p in _leaf_paths(data.get(section, {}))}
    sig |= {f"symptoms.{s}" for s in data.get("symptoms", {})}
    sig |= {f"romanized.{k}" for k in data.get("romanized", {})}
    lex = data.get("lexicon", {})
    for key, value in lex.items():
        if key in _LEXICON_SCHEMA_DICTS and isinstance(value, dict):
            sig |= {f"lexicon.{key}.{k}" for k in value}
        else:
            sig.add(f"lexicon.{key}")
    return sig


def completeness_report() -> dict[str, dict[str, list[str]]]:
    """For every non-English language list keys that are missing/extra versus English."""
    langs = load_languages()
    ref = schema_signature(langs[DEFAULT_LANGUAGE].data)
    return {
        code: {"missing": sorted(ref - schema_signature(l.data)), "extra": sorted(schema_signature(l.data) - ref)}
        for code, l in langs.items() if code != DEFAULT_LANGUAGE
    }
